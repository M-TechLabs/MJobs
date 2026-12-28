"""Controlled outage/restart proof for this project's fictional Compose stack."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from uuid import uuid4
from urllib.parse import quote

import httpx

from tests.integration.test_spine import PROFILE


MAX_CAPTURED_OUTPUT_BYTES = 2 * 1024 * 1024
_OUTPUT_CHUNK_BYTES = 64 * 1024
DEFAULT_RECOVERY_WAIT_SECONDS = 120
# The post-outage operation wait keeps the prior 120-second bound by default,
# but its clock now starts after Redis and worker/source-worker health waits,
# so the effective recovery budget is larger than 120 seconds. Raise only the
# operation bound, and only with stuck-vs-slow evidence, via this override.
DEFAULT_OPERATION_TIMEOUT_SECONDS = 120
RECOVERY_OPERATION_TIMEOUT_ENV = "MJOBS_RECOVERY_OPERATION_TIMEOUT_SECONDS"
MAX_OPERATION_STATE_HISTORY = 25
RECOVERY_KNOWN_OPERATION_STATES = frozenset({
    "QUEUED", "RUNNING", "COMPLETED", "FAILED", "BLOCKED", "CANCELLED",
    "DEAD_LETTERED", "DISCARDED",
})
RECOVERY_PENDING_OPERATION_STATES = frozenset({"QUEUED", "RUNNING"})
RECOVERY_DIAGNOSTIC_LOG_SERVICES = ("redis", "worker", "source-worker", "api")
RECOVERY_DIAGNOSTIC_LOG_TAIL = 200
RECOVERY_DIAGNOSTIC_QUEUES = (
    "mjobs-ai", "mjobs-application", "mjobs-company-discovery",
    "mjobs-discovery", "mjobs-document",
)
RECOVERY_DIAGNOSTIC_MAX_CONTAINERS = 30
RECOVERY_DIAGNOSTIC_MAX_OUTPUT_BYTES = 256 * 1024
MAX_DIAGNOSTIC_TEXT_CHARS = 400
MAX_DIAGNOSTIC_LOG_CHARS = 64 * 1024
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = REPOSITORY_ROOT / "compose.yml"
PROJECT_NAME_PATTERN = re.compile(r"mjobs-fixture-[a-f0-9]{12}\Z")
RECOVERY_RESTART_SERVICES = (
    "postgres", "redis", "mock", "api", "scheduler", "worker", "source-worker",
    "company-discovery-worker", "document-worker", "ai-worker",
)
RECOVERY_MUTATION_SERVICES = RECOVERY_RESTART_SERVICES
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key in recovery metadata")
        result[key] = value
    return result


def _response_json(response):
    """Decode one HTTP or browser JSON readback without accepting duplicate keys."""
    body = getattr(response, "body", None)
    raw = body() if callable(body) else getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray, str)):
        return json.loads(raw, object_pairs_hook=_unique_json_object)
    return response.json(object_pairs_hook=_unique_json_object)


def _request_json(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return _response_json(response)


def _decode_recovered_receipt(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique_json_object)
    except (UnicodeError, ValueError, TypeError):
        raise RuntimeError("Recovered fixture receipt metadata is ambiguous or invalid") from None


_RECOVERED_RECEIPT_PROGRAM = (
    "import sys,urllib.request;"
    "sys.stdout.write(urllib.request.urlopen("
    "'http://mock:8090/ats/receipts/'+sys.argv[1],timeout=5).read().decode('utf-8'))"
)


# Version 3 binds new captures to the bounded completeness probe.
# Legacy snapshots may be truncated even when their hashes match current data.
JOB_INVENTORY_VERSION = 3
JOB_INVENTORY_MAX_JOBS = 200
CANONICAL_JOB_FIELDS = (
    "company_id", "requisition", "title", "description", "skills", "location",
    "remote_type", "attributes", "company",
)
JOB_ROUTE_FIELDS = ("id", "company_id", "provider", "tenant", "requisition", "url")
SOURCE_COPY_FIELDS = ("source", "source_job_id", "source_url", "application_url")
VOLATILE_JOB_OBSERVATION_FIELDS = frozenset({"last_seen_at"})
VOLATILE_LIFECYCLE_FIELDS = frozenset({"observation_id", "observed_at"})
# Mirrors cli.live_feedback redaction patterns without importing Playwright here.
_DIAGNOSTIC_SENSITIVE_TEXT_PATTERNS = (
    re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE),
    re.compile(r"\b(?:bearer\s+)?(?:gh[pousr]_[A-Z0-9_]{12,}|sk-[A-Z0-9_-]{12,}|xox[baprs]-[A-Z0-9-]{12,})\b", re.IGNORECASE),
    re.compile(r"\beyJ[A-Z0-9_-]{5,}\.[A-Z0-9_-]{5,}\.[A-Z0-9_-]{5,}\b", re.IGNORECASE),
    re.compile(r"\b(?:password|passwd|token|api[_ -]?key|access[_ -]?token|auth[_ -]?token|client[_ -]?secret|cookie)\s*[:=]\s*[^\s,;]+", re.IGNORECASE),
    re.compile(r"(?<!\w)(?:\+?1[ .-]?)?(?:\(?\d{3}\)?[ .-]?)\d{3}[ .-]?\d{4}(?!\w)"),
)
_DIAGNOSTIC_SENSITIVE_LABEL_RE = re.compile(
    r"\b(password|passwd|cookie|token|api key|access key|gender|sex|race|ethnicity|"
    r"veteran|disability|sexual orientation|marital status|religion|pronouns?|"
    r"date of birth|birth date|social security|ssn|national id|work authorization|"
    r"citizenship|visa status)\b",
    re.IGNORECASE,
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_RECOVERY_REDIS_SNAPSHOT_PROGRAM = (
    "import json,os,sys;"
    "from redis import Redis;"
    "r=Redis.from_url(os.environ['MJOBS_REDIS_URL'],socket_connect_timeout=1,socket_timeout=1);"
    "required=('mjobs-ai','mjobs-application','mjobs-company-discovery','mjobs-discovery','mjobs-document');"
    "registry=sorted((x.decode() if isinstance(x,bytes) else str(x)) for x in r.smembers('rq:queues'));"
    "queues=sorted(set(required)|{x[9:] if x.startswith('rq:queue:') else x for x in registry})[:20];"
    "out={'queue_registry':registry[:20],"
    "'queues':{q:{'queued':int(r.llen('rq:queue:'+q)),'wip':int(r.zcard('rq:wip:'+q)),"
    "'scheduled':int(r.zcard('rq:scheduled:'+q)),'deferred':int(r.zcard('rq:deferred:'+q))} for q in queues},"
    "'workers':sorted((w.decode() if isinstance(w,bytes) else str(w)) for w in r.smembers('rq:workers'))[:50]};"
    "op=sys.argv[1] if len(sys.argv)>1 else '';"
    "out['operation_job']=({'status':(r.hget('rq:job:'+op,'status') or b'').decode('utf-8','replace')} "
    "if op and r.exists('rq:job:'+op) else None);"
    "print(json.dumps(out))"
)


def _run_bounded(command, *, timeout, action, environment=None):
    """Run a local recovery command with bounded retained stdout and a hard deadline."""
    try:
        process = subprocess.Popen(
            list(command), env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
        )
    except OSError as exc:
        raise RuntimeError(f"{action} could not start") from exc

    captured = bytearray()
    output_exceeded = threading.Event()

    def drain_stdout():
        try:
            while True:
                chunk = process.stdout.read(_OUTPUT_CHUNK_BYTES)
                if not chunk:
                    return
                available = max(0, MAX_CAPTURED_OUTPUT_BYTES - len(captured))
                if available:
                    captured.extend(chunk[:available])
                if len(chunk) > available:
                    output_exceeded.set()
        except (OSError, ValueError):
            return

    def drain_stderr():
        try:
            while process.stderr.read(_OUTPUT_CHUNK_BYTES):
                pass
        except (OSError, ValueError):
            return

    stdout_reader = threading.Thread(target=drain_stdout, daemon=True)
    stderr_reader = threading.Thread(target=drain_stderr, daemon=True)
    stdout_reader.start()
    stderr_reader.start()

    def stop_child():
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            process.wait(timeout=5)

    try:
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            if output_exceeded.is_set():
                stop_child()
                raise RuntimeError(f"{action} exceeded the captured-output limit")
            if time.monotonic() >= deadline:
                stop_child()
                raise RuntimeError(f"{action} timed out")
            time.sleep(0.01)

        returncode = process.wait()
        stdout_reader.join(timeout=1)
        stderr_reader.join(timeout=1)
        if output_exceeded.is_set():
            raise RuntimeError(f"{action} exceeded the captured-output limit")
        if returncode:
            raise RuntimeError(f"{action} failed with exit code {returncode}")
        text = bytes(captured).decode("utf-8", errors="replace")
        return text.replace("\r\n", "\n").replace("\r", "\n")
    finally:
        if process.poll() is None:
            stop_child()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        stdout_reader.join(timeout=1)
        stderr_reader.join(timeout=1)


def validate_project_name(value):
    if not isinstance(value, str) or PROJECT_NAME_PATTERN.fullmatch(value) is None:
        raise ValueError("Project name must match mjobs-fixture-[a-f0-9]{12}")
    return value


def validate_port(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1024 <= value <= 65535:
        raise ValueError("Port must be an integer from 1024 through 65535")
    return value


def _path_contains_symlink(path):
    candidate = Path(path)
    absolute = candidate if candidate.is_absolute() else REPOSITORY_ROOT / candidate
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        if part == "..":
            current = current.parent
            continue
        if part == ".":
            continue
        current = current / part
        is_junction = getattr(current, "is_junction", None)
        if current.is_symlink() or (is_junction is not None and is_junction()):
            return True
    return False


def resolve_compose_files(value=None):
    """Resolve an explicit root-first Compose file list confined to this checkout."""
    root = REPOSITORY_ROOT.resolve(strict=True)
    if _path_contains_symlink(COMPOSE_FILE):
        raise ValueError("Compose files must not be symlinks")
    root_compose = COMPOSE_FILE.resolve(strict=True)
    if value is None:
        value = os.environ.get("COMPOSE_FILE")
    raw_files = [str(root_compose)] if value is None or value == "" else value.split(os.pathsep)
    if not raw_files or any(not raw_path for raw_path in raw_files):
        raise ValueError("COMPOSE_FILE must contain non-empty file paths")

    resolved_files = []
    seen = set()
    for raw_path in raw_files:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = root / candidate
        if _path_contains_symlink(candidate):
            raise ValueError("Compose files must not be symlinks")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ValueError("Compose file does not exist") from exc
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Compose files must resolve inside the canonical workspace") from exc
        if not resolved.is_file():
            raise ValueError("Compose files must be regular files")
        if "," in str(resolved):
            raise ValueError("Compose file paths cannot contain commas")
        identity = os.path.normcase(str(resolved))
        if identity in seen:
            raise ValueError("COMPOSE_FILE must not contain duplicate paths")
        seen.add(identity)
        resolved_files.append(resolved)

    if not resolved_files or os.path.normcase(str(resolved_files[0])) != os.path.normcase(str(root_compose)):
        raise ValueError("COMPOSE_FILE must start with the repository compose.yml")
    return tuple(resolved_files)


def expected_config_files_label(config_files=None):
    config_files = _validated_compose_files(config_files)
    return ",".join(str(path) for path in config_files)


def _validated_compose_files(config_files=None):
    if config_files is None:
        return resolve_compose_files()
    return resolve_compose_files(os.pathsep.join(str(path) for path in config_files))


def compose(project_name, port, *arguments, config_files=None):
    project_name = validate_project_name(project_name)
    port = validate_port(port)
    config_files = _validated_compose_files(config_files)
    environment = os.environ.copy()
    environment.update(
        MJOBS_OPERATION_MODE="FIXTURE",
        MJOBS_COMPOSE_MOCK="1",
        COMPOSE_PROFILES="fixture",
        COMPOSE_PROJECT_NAME=project_name,
        MJOBS_PORT=str(port),
        COMPOSE_FILE=os.pathsep.join(str(path) for path in config_files),
    )
    command = [
        "docker", "compose",
        *[item for path in config_files for item in ("--file", str(path))],
        "--project-directory", str(REPOSITORY_ROOT.resolve()),
        "--profile", "fixture", "--project-name", project_name,
        *arguments,
    ]
    return _run_bounded(command,
                        environment=environment, timeout=90, action="Project Compose action")


def restart_recovery_services(project_name, port, *, config_files=None):
    """Restart every stateful service, including the durable discovery scheduler."""
    return compose(project_name, port, "restart", *RECOVERY_RESTART_SERVICES, config_files=config_files)


def worker_restart_count(project_name, port, *, config_files=None):
    """Read the restart count for this project's worker only."""
    containers = compose(project_name, port, "ps", "--all", "-q", "worker", config_files=config_files).split()
    if len(containers) != 1:
        raise RuntimeError("Project recovery worker target was missing or ambiguous")
    # Redis is deliberately unavailable here: the supervised worker can be
    # between exits and restarts. Observe its count without relaxing preflight.
    return inspect_container(project_name, "worker", containers[0], config_files=config_files,
                             require_running=False)["restart_count"]


def inspect_container(project_name, service, container_id, *, config_files=None, require_running=True):
    inspected = _run_bounded(
        ["docker", "inspect", "--format",
         "{{json .Config.Labels}}|{{.RestartCount}}|{{.State.Status}}", container_id],
        timeout=10, action="Inspect recovery container",
    ).strip()
    pieces = inspected.split("|")
    if len(pieces) != 3:
        raise RuntimeError("Project recovery container inspection was malformed")
    try:
        labels = json.loads(pieces[0], object_pairs_hook=_unique_json_object)
        count = int(pieces[1])
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("Project recovery container inspection was malformed") from exc
    expected_labels = {
        "com.docker.compose.project": project_name,
        "com.docker.compose.service": service,
        "com.docker.compose.project.config_files": expected_config_files_label(config_files),
        "com.docker.compose.project.working_dir": str(REPOSITORY_ROOT.resolve()),
    }
    if not isinstance(labels, dict) or any(labels.get(key) != value for key, value in expected_labels.items()):
        raise RuntimeError(f"Project recovery {service} inspection returned an unexpected target")
    allowed_statuses = ("running",) if require_running else ("running", "restarting", "exited")
    if pieces[2] not in allowed_statuses:
        raise RuntimeError(f"Project recovery {service} target is not running")
    return {"restart_count": count, "status": pieces[2]}


def preflight_recovery_targets(project_name, port, *, config_files=None):
    """Verify every container target before any recovery stop/start/restart command."""
    targets = {}
    for service in RECOVERY_MUTATION_SERVICES:
        containers = compose(project_name, port, "ps", "--all", "-q", service, config_files=config_files).split()
        if len(containers) != 1:
            raise RuntimeError(f"Project recovery {service} target was missing or ambiguous")
        inspected = inspect_container(project_name, service, containers[0], config_files=config_files)
        targets[service] = {"container_id": containers[0], **inspected}
    return targets


def container_health(container_id):
    """Read bounded status-only health evidence for a preflight-verified container."""
    result = _run_bounded([
        "docker", "inspect", "--format",
        "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}",
        container_id,
    ], timeout=10, action="Inspect fixture container health").strip().split("|")
    if (len(result) != 2 or result[0] not in {
            "created", "running", "paused", "restarting", "removing", "exited", "dead"}
            or result[1] not in {"healthy", "unhealthy", "starting"}):
        raise RuntimeError("Fixture container health check is missing or malformed")
    return {"status": result[0], "health": result[1]}


def healthy_containers(targets):
    if set(targets) != set(RECOVERY_RESTART_SERVICES):
        raise RuntimeError("Fixture container health targets are incomplete")
    snapshot = {service: container_health(target["container_id"])
                for service, target in targets.items()}
    return snapshot if all(row == {"status": "running", "health": "healthy"}
                           for row in snapshot.values()) else False


def resolve_operation_timeout_seconds(value=None):
    """Resolve the post-outage operation wait bound without changing other deadlines."""
    if value is None:
        raw = os.environ.get(RECOVERY_OPERATION_TIMEOUT_ENV)
        if raw is None or raw.strip() == "":
            return DEFAULT_OPERATION_TIMEOUT_SECONDS
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{RECOVERY_OPERATION_TIMEOUT_ENV} must be a positive finite number"
            ) from exc
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or float(value) <= 0):
        raise ValueError("Recovery operation timeout must be a positive finite number")
    return value


def _format_seconds(value):
    numeric = float(value)
    return str(int(numeric)) if numeric.is_integer() else f"{numeric:g}"


def redact_diagnostic_text(value, *, limit=MAX_DIAGNOSTIC_TEXT_CHARS):
    text = str(value if value is not None else "")
    if _DIAGNOSTIC_SENSITIVE_LABEL_RE.search(text):
        text = "[REDACTED]"
    else:
        for pattern in _DIAGNOSTIC_SENSITIVE_TEXT_PATTERNS:
            text = pattern.sub("[REDACTED]", text)
    if limit is not None and len(text) > limit:
        text = text[:limit] + "...[truncated]"
    return text


def _sanitize_diagnostic_value(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact_diagnostic_text(value)
    if isinstance(value, dict):
        return {
            redact_diagnostic_text(str(key), limit=64): _sanitize_diagnostic_value(item)
            for key, item in list(value.items())[:32]
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_diagnostic_value(item) for item in list(value)[:64]]
    return redact_diagnostic_text(str(value))


def sanitize_compose_logs(text, *, max_chars=MAX_DIAGNOSTIC_LOG_CHARS):
    """Keep bounded, redacted logs; retain the tail most likely to explain a timeout."""
    normalized = _ANSI_ESCAPE_RE.sub("", str(text or ""))
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    lines = [_CONTROL_CHARACTER_RE.sub("", line) for line in normalized.splitlines()]
    sanitized = [redact_diagnostic_text(line, limit=None) for line in lines]
    joined = "\n".join(sanitized)
    if len(joined) > max_chars:
        return joined[-max_chars:], True
    return joined, False


def _safe_operation_identifier(value):
    if (isinstance(value, str) and REQUEST_ID_PATTERN.fullmatch(value) is not None):
        return value
    return "UNKNOWN"


def _operation_diagnostic_summary(record, operation_id=None):
    record = record if isinstance(record, dict) else {}
    state_value = record.get("state")
    state = (state_value if isinstance(state_value, str)
             and state_value in RECOVERY_KNOWN_OPERATION_STATES else "UNKNOWN")
    summary = {
        "operation_id": _safe_operation_identifier(
            operation_id if operation_id is not None else record.get("id")),
        "state": state,
    }
    for key in ("error", "error_category", "current_step", "next_attempt_at",
                "lease_expires_at", "started_at", "updated_at", "completed_at",
                "last_attempt_at", "kind"):
        value = record.get(key)
        summary[key] = (redact_diagnostic_text(value, limit=200)
                        if isinstance(value, str) else None)
    for key in ("progress", "attempt_count", "retry_count"):
        value = record.get(key)
        summary[key] = value if type(value) is int else None
    return summary


def _format_operation_summary(summary):
    parts = []
    for key in ("error", "error_category", "current_step", "progress",
                "attempt_count", "retry_count", "next_attempt_at",
                "lease_expires_at"):
        value = summary.get(key)
        if value is not None:
            parts.append(f"{key}={value}")
    return ", ".join(parts) if parts else "no detail"


def _operation_wait_state(summary, *, elapsed, timeout_seconds, last_http_error,
                          poll_errors, state_history, observed_samples,
                          last_observed_elapsed):
    return {
        **summary,
        "elapsed_seconds": elapsed,
        "timeout_seconds": timeout_seconds,
        "last_http_error": last_http_error,
        "poll_errors": poll_errors,
        "observed_samples": observed_samples,
        "last_observed_elapsed_seconds": last_observed_elapsed,
        "state_history": list(state_history),
    }


class OperationRecoveryError(RuntimeError):
    """A recovered fixture operation reached a non-COMPLETED terminal state."""

    def __init__(self, message, *, operation_state=None):
        super().__init__(message)
        self.operation_state = dict(operation_state or {})


class OperationRecoveryTimeout(TimeoutError):
    """The post-outage operation wait expired with sanitized state attached."""

    def __init__(self, message, *, operation_state=None):
        super().__init__(message)
        self.operation_state = dict(operation_state or {})


def wait_for_operation_completion(read_operation, operation_id, *,
                                  timeout_seconds=DEFAULT_OPERATION_TIMEOUT_SECONDS,
                                  clock=time.monotonic, sleep=time.sleep):
    """Wait for this operation to reach COMPLETED; fail fast on terminal states."""
    timeout_seconds = resolve_operation_timeout_seconds(timeout_seconds)
    started = clock()
    deadline = started + timeout_seconds
    summary = _operation_diagnostic_summary({}, operation_id)
    last_http_error = None
    poll_errors = 0
    state_history = []
    last_history_key = None
    observed_samples = 0
    last_observed_elapsed = None
    while True:
        try:
            record = read_operation()
        except (httpx.HTTPError, ValueError) as exc:
            poll_errors += 1
            last_http_error = redact_diagnostic_text(
                f"{type(exc).__name__}: {exc}", limit=200)
        else:
            if not isinstance(record, dict):
                poll_errors += 1
                last_http_error = "Invalid operation response"
            else:
                summary = _operation_diagnostic_summary(record, operation_id)
                observed_samples += 1
                last_observed_elapsed = round(clock() - started, 3)
                history_key = tuple(summary[key] for key in (
                    "state", "error", "error_category", "current_step",
                    "progress", "attempt_count", "retry_count",
                    "next_attempt_at", "lease_expires_at"))
                if history_key != last_history_key:
                    if len(state_history) >= MAX_OPERATION_STATE_HISTORY:
                        state_history = (
                            state_history[:1]
                            + state_history[-(MAX_OPERATION_STATE_HISTORY - 2):])
                    state_history.append({
                        **summary,
                        "elapsed_seconds": last_observed_elapsed,
                    })
                    last_history_key = history_key
                if summary["state"] == "COMPLETED":
                    return record
                if summary["state"] not in RECOVERY_PENDING_OPERATION_STATES:
                    elapsed = round(clock() - started, 3)
                    detail = _format_operation_summary(summary)
                    suffix = (f"; poll_errors={poll_errors}, last_http_error={last_http_error}"
                              if last_http_error is not None else f"; poll_errors={poll_errors}")
                    raise OperationRecoveryError(
                        f"Project recovery operation {summary['operation_id']} ended in "
                        f"non-COMPLETED state {summary['state']} ({detail}) "
                        f"after {elapsed}s{suffix}",
                        operation_state=_operation_wait_state(
                            summary, elapsed=elapsed, timeout_seconds=timeout_seconds,
                            last_http_error=last_http_error, poll_errors=poll_errors,
                            state_history=state_history, observed_samples=observed_samples,
                            last_observed_elapsed=last_observed_elapsed),
                    )
        remaining = deadline - clock()
        if remaining <= 0:
            elapsed = round(clock() - started, 3)
            detail = _format_operation_summary(summary)
            suffix = (f"; poll_errors={poll_errors}, last_http_error={last_http_error}"
                      if last_http_error is not None else f"; poll_errors={poll_errors}")
            raise OperationRecoveryTimeout(
                f"Project recovery did not complete within "
                f"{_format_seconds(timeout_seconds)} seconds; operation "
                f"{summary['operation_id']} last state {summary['state']} ({detail}) "
                f"after {elapsed}s{suffix}",
                operation_state=_operation_wait_state(
                    summary, elapsed=elapsed, timeout_seconds=timeout_seconds,
                    last_http_error=last_http_error, poll_errors=poll_errors,
                    state_history=state_history, observed_samples=observed_samples,
                    last_observed_elapsed=last_observed_elapsed),
            )
        sleep(min(0.5, remaining))


def wait_for_healthy_services(project_name, port, services, *, config_files=None,
                              timeout_seconds=None,
                              clock=time.monotonic, sleep=time.sleep):
    """Verify named fixture containers are running and healthy before proceeding."""
    project_name = validate_project_name(project_name)
    port = validate_port(port)
    if timeout_seconds is None:
        timeout_seconds = DEFAULT_RECOVERY_WAIT_SECONDS
    services = tuple(services)
    if (not services or len(set(services)) != len(services)
            or any(service not in RECOVERY_RESTART_SERVICES for service in services)):
        raise ValueError("Recovery health wait requires unique known fixture services")
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds)) or float(timeout_seconds) <= 0):
        raise ValueError("Recovery health timeout must be a positive finite number")
    targets = {}
    for service in services:
        containers = compose(
            project_name, port, "ps", "--all", "-q", service,
            config_files=config_files).split()
        if len(containers) != 1:
            raise RuntimeError(f"Project recovery {service} target was missing or ambiguous")
        inspect_container(project_name, service, containers[0],
                          config_files=config_files, require_running=False)
        targets[service] = containers[0]
    started = clock()
    deadline = started + timeout_seconds
    last = {service: {"status": "unknown", "health": "unknown"} for service in services}
    while True:
        ready = True
        for service, container_id in targets.items():
            try:
                probe = container_health(container_id)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                probe = {"status": "unavailable", "health": "unknown"}
            last[service] = probe
            if probe != {"status": "running", "health": "healthy"}:
                ready = False
        if ready:
            return dict(last)
        remaining = deadline - clock()
        if remaining <= 0:
            elapsed = round(clock() - started, 3)
            summary = "; ".join(
                f"{service}={last[service]['status']}/{last[service]['health']}"
                for service in services)
            raise TimeoutError(
                f"Project recovery {', '.join(services)} health was not ready within "
                f"{_format_seconds(timeout_seconds)} seconds ({summary}) after {elapsed}s")
        sleep(min(0.5, remaining))


def capture_redis_snapshot(project_name, port, operation_id=None, *, config_files=None):
    """Capture bounded Redis queue lengths, workers, and RQ job status."""
    project_name = validate_project_name(project_name)
    port = validate_port(port)
    safe_operation_id = (_safe_operation_identifier(operation_id)
                         if operation_id is not None else "")
    if safe_operation_id == "UNKNOWN":
        safe_operation_id = ""
    try:
        raw = compose(
            project_name, port, "exec", "-T", "api", "python", "-c",
            _RECOVERY_REDIS_SNAPSHOT_PROGRAM, safe_operation_id,
            config_files=config_files)
    except Exception as exc:
        return {"error": redact_diagnostic_text(
            f"{type(exc).__name__}: {exc}", limit=200)}
    if len(raw) > RECOVERY_DIAGNOSTIC_MAX_OUTPUT_BYTES:
        return {"error": "Redis snapshot output exceeded the bounded limit"}
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (TypeError, ValueError):
        return {"error": "Redis snapshot output was malformed"}
    if not isinstance(parsed, dict):
        return {"error": "Redis snapshot output was malformed"}
    return _sanitize_diagnostic_value(parsed)


def _snapshot_field(row, *keys):
    for key in keys:
        if key in row:
            return row[key]
    return None


def capture_container_snapshot(project_name, port, *, config_files=None):
    """Capture bounded Compose ps service/state/health rows without command output."""
    project_name = validate_project_name(project_name)
    port = validate_port(port)
    try:
        raw = compose(project_name, port, "ps", "--all", "--format", "json",
                      config_files=config_files)
    except Exception as exc:
        return {"error": redact_diagnostic_text(
            f"{type(exc).__name__}: {exc}", limit=200)}
    if len(raw) > RECOVERY_DIAGNOSTIC_MAX_OUTPUT_BYTES:
        return {"error": "Container snapshot output exceeded the bounded limit"}
    stripped = _ANSI_ESCAPE_RE.sub("", raw).strip()
    rows = []
    if stripped:
        try:
            if stripped.startswith("["):
                parsed = json.loads(stripped, object_pairs_hook=_unique_json_object)
                if not isinstance(parsed, list):
                    return {"error": "Container snapshot output was malformed"}
                rows = parsed
            else:
                rows = [json.loads(line, object_pairs_hook=_unique_json_object)
                        for line in stripped.splitlines() if line.strip()]
        except (TypeError, ValueError):
            return {"error": "Container snapshot output was malformed"}
    containers = []
    for row in rows[:RECOVERY_DIAGNOSTIC_MAX_CONTAINERS]:
        if not isinstance(row, dict):
            continue
        def text_field(*keys, limit):
            value = _snapshot_field(row, *keys)
            return (redact_diagnostic_text(value, limit=limit)
                    if isinstance(value, str) else None)
        exit_code = _snapshot_field(row, "ExitCode", "exit_code")
        restart_count = _snapshot_field(row, "RestartCount", "restart_count")
        containers.append({
            "service": text_field("Service", "service", limit=80),
            "name": text_field("Name", "name", limit=120),
            "state": text_field("State", "state", limit=40),
            "health": text_field("Health", "health", limit=40),
            "exit_code": exit_code if type(exit_code) is int else None,
            "restart_count": restart_count if type(restart_count) is int else None,
        })
    return {
        "containers": containers,
        "truncated": len(rows) > RECOVERY_DIAGNOSTIC_MAX_CONTAINERS,
    }


def capture_recovery_diagnostics(project_name, port, *, config_files=None,
                                 failure=None, operation_state=None,
                                 operation_id=None):
    """Build a bounded, redacted failure document with logs, snapshots, and state."""
    project_name = validate_project_name(project_name)
    port = validate_port(port)
    if operation_id is None and isinstance(operation_state, dict):
        operation_id = operation_state.get("operation_id")
    safe_operation_id = (_safe_operation_identifier(operation_id)
                         if operation_id is not None else "")
    if safe_operation_id == "UNKNOWN":
        safe_operation_id = ""
    logs_error = None
    raw_logs = ""
    try:
        raw_logs = compose(
            project_name, port, "logs", "--no-color",
            "--tail", str(RECOVERY_DIAGNOSTIC_LOG_TAIL),
            *RECOVERY_DIAGNOSTIC_LOG_SERVICES, config_files=config_files)
    except Exception as exc:
        logs_error = redact_diagnostic_text(f"{type(exc).__name__}: {exc}", limit=200)
    sanitized_logs, truncated = sanitize_compose_logs(raw_logs)
    logs = {
        "services": list(RECOVERY_DIAGNOSTIC_LOG_SERVICES),
        "tail": RECOVERY_DIAGNOSTIC_LOG_TAIL,
        "sanitized": True,
        "truncated": truncated,
        "text": sanitized_logs,
    }
    if logs_error is not None:
        logs["error"] = logs_error
    return {
        "result": "FAILED",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "project_name": project_name,
        "port": port,
        "failure": (redact_diagnostic_text(failure, limit=600)
                    if failure is not None else None),
        "operation": _sanitize_diagnostic_value(operation_state or {}),
        "redis_snapshot": capture_redis_snapshot(
            project_name, port, safe_operation_id or None, config_files=config_files),
        "containers": capture_container_snapshot(
            project_name, port, config_files=config_files),
        "compose_logs": logs,
    }


def recovery_failure_evidence_path(evidence_path):
    path = Path(evidence_path)
    return path.with_name(path.stem + "-failure.json")


def write_recovery_diagnostics(evidence_path, document):
    """Write the sanitized failure document beside evidence for ci-*.json upload."""
    path = recovery_failure_evidence_path(evidence_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        return path, None
    except OSError as exc:
        return None, redact_diagnostic_text(f"{type(exc).__name__}: {exc}", limit=200)


def validate_implementation_progress(progress):
    """Validate that implementation progress contains required authoritative checkpoint fields."""
    if isinstance(progress, (str, Path)):
        progress_path = Path(progress)
        if not progress_path.is_file():
            raise ValueError(f"Implementation progress file does not exist: {progress}")
        try:
            progress = json.loads(progress_path.read_text(encoding="utf-8"),
                                  object_pairs_hook=_unique_json_object)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Implementation progress file is corrupt: {progress}") from exc
    if not isinstance(progress, dict):
        raise ValueError("Implementation progress must be a dictionary")
    from tools.verification.progress import AUTHORITATIVE_FIELDS
    for field in AUTHORITATIVE_FIELDS:
        if field not in progress:
            raise ValueError(f"Implementation progress missing authoritative field: {field}")
        if field in ("completed_steps", "files_added", "files_modified", "tests_completed",
                     "tests_remaining", "migrations_applied", "live_integrations_tested",
                     "known_errors", "known_limitations"):
            if not isinstance(progress[field], (list, tuple)):
                raise ValueError(f"Implementation progress field {field} must be a list")
        elif field in ("current_phase", "last_safe_checkpoint"):
            if not isinstance(progress[field], (str, dict)) or (isinstance(progress[field], str) and not progress[field].strip()):
                raise ValueError(f"Implementation progress field {field} must be a valid checkpoint value")
    return progress


def validate_baseline(baseline):
    """Require the exact connected UI evidence needed for receipt-only replay."""
    if not isinstance(baseline, dict):
        raise ValueError("Baseline must be a UI evidence object")
    if 'local_persistence' in baseline:
        from cli.local_persistence_acceptance import validate
        validate(baseline['local_persistence'])
    if 'implementation_progress' in baseline:
        validate_implementation_progress(baseline['implementation_progress'])
    for key in ("profile_id", "application_id", "operation_id", "request_id"):
        value = baseline.get(key)
        if not isinstance(value, str) or REQUEST_ID_PATTERN.fullmatch(value) is None:
            raise ValueError("Baseline is missing or has an invalid recovery identifier: " + key)
    if baseline.get("external_submission_enabled") is not False:
        raise ValueError("Baseline must prove external submission is disabled")
    if "job_inventory" in baseline:
        validate_public_job_inventory(baseline["job_inventory"])
        if baseline["job_inventory"]["profile_id"] != baseline["profile_id"]:
            raise ValueError("Baseline job inventory must match its profile")
    confirmation = baseline.get("confirmation")
    if (not isinstance(confirmation, dict)
            or confirmation.get("application_id") != baseline["application_id"]
            or not isinstance(confirmation.get("receipt"), str)
            or not confirmation["receipt"]
            or type(confirmation.get("submission_count")) is not int
            or confirmation["submission_count"] != 1):
        raise ValueError("Baseline must contain the matching single mock confirmation")
    return baseline


def _inventory_digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()


def _stable_job_projection(value):
    """Retain stable content while excluding collection-specific lifecycle identity/time."""
    if isinstance(value, dict):
        projection = {}
        for key, item in value.items():
            if key in VOLATILE_JOB_OBSERVATION_FIELDS:
                continue
            if key == "lifecycle" and isinstance(item, dict):
                projection[key] = {
                    field: _stable_job_projection(field_value)
                    for field, field_value in item.items()
                    if field not in VOLATILE_LIFECYCLE_FIELDS
                }
            else:
                projection[key] = _stable_job_projection(item)
        return projection
    if isinstance(value, list):
        return [_stable_job_projection(item) for item in value]
    return value


def validate_public_job_inventory(inventory):
    if isinstance(inventory, dict) and type(inventory.get('schema_version')) is int and inventory['schema_version'] == 4:
        return validate_persisted_job_inventory(inventory)
    if (isinstance(inventory, dict)
            and type(inventory.get("schema_version")) is int
            and inventory["schema_version"] in (1, 2)):
        raise ValueError("Legacy public job inventory requires a fresh complete baseline")
    if (not isinstance(inventory, dict)
            or set(inventory) != {"schema_version", "profile_id", "job_count",
                                  "source_copy_count", "jobs", "sha256"}
            or type(inventory["schema_version"]) is not int
            or inventory["schema_version"] != JOB_INVENTORY_VERSION
            or not isinstance(inventory["profile_id"], str) or not inventory["profile_id"]
            or type(inventory["job_count"]) is not int
            or not 1 <= inventory["job_count"] <= JOB_INVENTORY_MAX_JOBS
            or type(inventory["source_copy_count"]) is not int or inventory["source_copy_count"] < 1
            or not isinstance(inventory["jobs"], list)
            or len(inventory["jobs"]) != inventory["job_count"]
            or not isinstance(inventory["sha256"], str)
            or re.fullmatch(r"[a-f0-9]{64}", inventory["sha256"]) is None):
        raise ValueError("Invalid public job/source-copy inventory")
    ids = set()
    total_sources = 0
    for row in inventory["jobs"]:
        if (not isinstance(row, dict)
                or set(row) != {"job_id", "canonical_sha256", "source_copy_count",
                                "source_copies_sha256"}
                or not isinstance(row["job_id"], str) or not row["job_id"]
                or row["job_id"] in ids
                or type(row["source_copy_count"]) is not int or row["source_copy_count"] < 1
                or any(not isinstance(row[key], str)
                       or re.fullmatch(r"[a-f0-9]{64}", row[key]) is None
                       for key in ("canonical_sha256", "source_copies_sha256"))):
            raise ValueError("Invalid public job/source-copy inventory row")
        ids.add(row["job_id"])
        total_sources += row["source_copy_count"]
    if (total_sources != inventory["source_copy_count"]
            or _inventory_digest(inventory["jobs"]) != inventory["sha256"]):
        raise ValueError("Public job/source-copy inventory checksum mismatch")
    return inventory


def collect_public_job_inventory(get_json, profile_id):
    """Hash a complete bounded public profile view, refusing a possibly truncated page.

    Request one sentinel row beyond the detail-read budget. Visibility defaults
    remain those of GET /jobs; this is not an unfiltered database inventory.
    """
    if not isinstance(profile_id, str) or not profile_id:
        raise ValueError("Job inventory requires a profile ID")
    encoded_profile = quote(profile_id, safe="")
    listed = get_json(
        "/jobs?profile_id=" + encoded_profile + f"&limit={JOB_INVENTORY_MAX_JOBS + 1}")
    rows = listed.get("jobs") if isinstance(listed, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("Public job inventory requires at least one profile-scoped job")
    if len(rows) > JOB_INVENTORY_MAX_JOBS:
        raise ValueError(
            f"Public job inventory exceeds the {JOB_INVENTORY_MAX_JOBS}-job verification budget")
    job_ids = [row.get("id") for row in rows if isinstance(row, dict)]
    if len(job_ids) != len(rows) or any(not isinstance(value, str) or not value for value in job_ids):
        raise ValueError("Public job listing contains an invalid job identity")
    if len(set(job_ids)) != len(job_ids):
        raise ValueError("Public job listing contains duplicate canonical identities")
    inventory_rows = []
    for job_id in sorted(job_ids):
        detail = get_json("/jobs/" + quote(job_id, safe="") + "?profile_id=" + encoded_profile)
        if not isinstance(detail, dict) or detail.get("id") != job_id:
            raise ValueError("Public canonical job detail changed identity")
        if any(field not in detail for field in CANONICAL_JOB_FIELDS):
            raise ValueError("Public canonical job detail is missing stable fields")
        routes = detail.get("routes")
        postings = detail.get("postings")
        if not isinstance(routes, list) or not routes or not isinstance(postings, list) or not postings:
            raise ValueError("Public job is missing application routes or source copies")
        canonical = {"job_id": job_id,
                     "fields": _stable_job_projection(
                         {field: detail[field] for field in CANONICAL_JOB_FIELDS}),
                     "routes": sorted(({field: route.get(field) for field in JOB_ROUTE_FIELDS}
                                       for route in routes),
                                      key=lambda route: (str(route["provider"]), str(route["tenant"]),
                                                         str(route["requisition"]), str(route["id"])))}
        source_copies = []
        for posting in postings:
            if not isinstance(posting, dict) or any(field not in posting for field in SOURCE_COPY_FIELDS):
                raise ValueError("Public posting source copy is missing stable identity fields")
            source_copies.append({**{field: posting[field] for field in SOURCE_COPY_FIELDS},
                                  "raw_sha256": _inventory_digest(
                                      _stable_job_projection(posting.get("raw")))})
        source_copies.sort(key=lambda row: (str(row["source"]), str(row["source_job_id"]),
                                            str(row["source_url"])))
        inventory_rows.append({"job_id": job_id,
                               "canonical_sha256": _inventory_digest(canonical),
                               "source_copy_count": len(source_copies),
                               "source_copies_sha256": _inventory_digest(source_copies)})
    result = {"schema_version": JOB_INVENTORY_VERSION, "profile_id": profile_id,
              "job_count": len(inventory_rows),
              "source_copy_count": sum(row["source_copy_count"] for row in inventory_rows),
              "jobs": inventory_rows, "sha256": _inventory_digest(inventory_rows)}
    return validate_public_job_inventory(result)


def validate_persisted_job_inventory(inventory):
    from packages.persistence.job_inventory import MAX_JOBS, MAX_COPIES, MAX_PER_JOB, SCOPE, HEX, digest, snapshot_digest
    def require(condition):
        if not condition:
            raise ValueError('Invalid complete persisted job inventory')
    def checksum(value):
        return isinstance(value, str) and HEX.fullmatch(value) is not None
    require(isinstance(inventory, dict) and set(inventory) == {
        'schema_version', 'scope', 'profile_id', 'profile_version', 'job_count',
        'source_copy_count', 'jobs', 'sha256', 'snapshot_sha256'})
    require(type(inventory['schema_version']) is int and inventory['schema_version'] == 4
        and inventory['scope'] == SCOPE and isinstance(inventory['profile_id'], str)
        and 1 <= len(inventory['profile_id']) <= 128 and checksum(inventory['profile_version'])
        and type(inventory['job_count']) is int and 0 <= inventory['job_count'] <= MAX_JOBS
        and type(inventory['source_copy_count']) is int and 0 <= inventory['source_copy_count'] <= MAX_COPIES
        and isinstance(inventory['jobs'], list) and len(inventory['jobs']) == inventory['job_count'])
    previous, count, posting_ids = None, 0, set()
    for row in inventory['jobs']:
        require(isinstance(row, dict) and set(row) == {'job_id', 'canonical_sha256', 'route_count',
            'source_copy_count', 'source_copies', 'source_copies_sha256'})
        require(isinstance(row['job_id'], str) and 1 <= len(row['job_id']) <= 128
            and (previous is None or row['job_id'] > previous) and checksum(row['canonical_sha256'])
            and type(row['route_count']) is int and 0 <= row['route_count'] <= MAX_PER_JOB
            and type(row['source_copy_count']) is int and 0 <= row['source_copy_count'] <= MAX_PER_JOB
            and isinstance(row['source_copies'], list) and len(row['source_copies']) == row['source_copy_count'])
        previous = row['job_id']
        previous_copy = None
        for copy in row['source_copies']:
            require(isinstance(copy, dict) and set(copy) == {'posting_id', 'source', 'source_job_id', 'source_url', 'sha256'})
            require(all(isinstance(copy[key], str) and copy[key] for key in ('posting_id', 'source', 'source_job_id', 'source_url'))
                and len(copy['posting_id']) <= 128 and len(copy['source']) <= 200
                and len(copy['source_job_id']) <= 128 and len(copy['source_url']) <= 2000
                and checksum(copy['sha256']) and copy['posting_id'] not in posting_ids
                and (previous_copy is None or copy['posting_id'] > previous_copy))
            previous_copy = copy['posting_id']
            posting_ids.add(copy['posting_id'])
        require(row['source_copies_sha256'] == digest(row['source_copies']))
        count += row['source_copy_count']
    require(count == inventory['source_copy_count'] and inventory['sha256'] == digest(inventory['jobs'])
        and inventory['snapshot_sha256'] == snapshot_digest(inventory['profile_id'], inventory['profile_version'], inventory['jobs']))
    return inventory


def collect_persisted_job_inventory(get_json, profile_id):
    """Capture all persisted jobs through bounded, snapshot-bound keyset pages.

    No legacy-list fallback: a missing endpoint, changing snapshot, malformed page
    or explicit capacity refusal is not evidence of complete persistence.
    """
    from packages.persistence.job_inventory import MAX_JOBS, MAX_COPIES, PAGE_SIZE, SCOPE, HEX, digest
    if not isinstance(profile_id, str) or not 1 <= len(profile_id) <= 128:
        raise ValueError('Job inventory requires a profile ID')
    prefix = '/profiles/' + quote(profile_id, safe='') + '/job-inventory'
    common_keys = ('schema_version', 'scope', 'profile_id', 'profile_version', 'total', 'source_copy_count', 'snapshot_sha256')
    common, rows, cursor, after, cursors = None, [], None, None, set()

    def check_page(page):
        if (not isinstance(page, dict) or set(page) != {*common_keys, 'after', 'jobs', 'complete', 'next_cursor'}
                or type(page['schema_version']) is not int or page['schema_version'] != 4
                or page['scope'] != SCOPE or page['profile_id'] != profile_id
                or not isinstance(page['profile_version'], str) or not HEX.fullmatch(page['profile_version'])
                or not isinstance(page['snapshot_sha256'], str) or not HEX.fullmatch(page['snapshot_sha256'])
                or type(page['total']) is not int or not 0 <= page['total'] <= MAX_JOBS
                or type(page['source_copy_count']) is not int or not 0 <= page['source_copy_count'] <= MAX_COPIES
                or not isinstance(page['jobs'], list) or len(page['jobs']) > PAGE_SIZE
                or type(page['complete']) is not bool
                or (page['complete'] and page['next_cursor'] is not None)
                or (not page['complete'] and (not isinstance(page['next_cursor'], str)
                    or not 1 <= len(page['next_cursor']) <= 1024 or not page['jobs']))):
            raise ValueError('Invalid persisted inventory page')
        actual = {key: page[key] for key in common_keys}
        if common is not None and actual != common:
            raise ValueError('Persisted inventory snapshot changed between pages')
        return actual

    for _ in range(MAX_JOBS // PAGE_SIZE + 1):
        path = prefix + '?limit=' + str(PAGE_SIZE)
        if cursor is not None:
            path += '&cursor=' + quote(cursor, safe='')
        page = get_json(path)
        common = check_page(page)
        if page['after'] != after:
            raise ValueError('Persisted inventory keyset boundary changed')
        for row in page['jobs']:
            if (not isinstance(row, dict) or not isinstance(row.get('job_id'), str)
                    or (after is not None and row['job_id'] <= after)):
                raise ValueError('Persisted inventory duplicate or unordered job')
            rows.append(row)
            after = row['job_id']
        if len(rows) > common['total']:
            raise ValueError('Persisted inventory exceeded declared total')
        if page['complete']:
            if len(rows) != common['total']:
                raise ValueError('Persisted inventory missing jobs')
            break
        cursor = page['next_cursor']
        if cursor in cursors:
            raise ValueError('Persisted inventory repeated cursor')
        cursors.add(cursor)
    else:
        raise ValueError('Persisted inventory page budget exceeded')
    result = dict(schema_version=4, scope=SCOPE, profile_id=profile_id,
        profile_version=common['profile_version'], job_count=len(rows), source_copy_count=common['source_copy_count'],
        jobs=rows, sha256=digest(rows), snapshot_sha256=common['snapshot_sha256'])
    validate_persisted_job_inventory(result)
    confirmation = get_json(prefix + '?limit=1&snapshot_sha256=' + common['snapshot_sha256'])
    check_page(confirmation)
    if (confirmation['after'] is not None or confirmation['jobs'] != rows[:1]
            or len(confirmation['jobs']) != min(common['total'], 1)
            or confirmation['complete'] != (common['total'] <= 1)):
        raise ValueError('Persisted inventory final confirmation changed')
    return result


def collect_baseline_job_inventory(get_json, baseline):
    """Never silently change a baseline's scope or schema during recovery."""
    inventory = validate_public_job_inventory(baseline['job_inventory'])
    collector = collect_persisted_job_inventory if inventory['schema_version'] == 4 else collect_public_job_inventory
    return collector(get_json, baseline['profile_id'])


def compare_public_job_inventory(baseline, before_restart, after_restart):
    """Compare an explicit UI baseline with public readbacks around service restart."""
    if "job_inventory" not in baseline:
        return {"result": "NOT_RUN",
                "reason": "Baseline has no canonical public job/source-copy inventory"}
    expected = validate_public_job_inventory(baseline["job_inventory"])
    before = validate_public_job_inventory(before_restart)
    after = validate_public_job_inventory(after_restart)
    if not (expected['schema_version'] == before['schema_version'] == after['schema_version']):
        raise ValueError('Job inventory scope/schema changed across restart')
    if not (expected["profile_id"] == before["profile_id"] == after["profile_id"]):
        raise ValueError("Public job/source inventory profile changed across restart")
    if expected["sha256"] != before["sha256"]:
        raise ValueError("Pre-restart public job/source inventory differs from UI baseline")
    if before["sha256"] != after["sha256"]:
        raise ValueError("Public job/source inventory changed across restart")
    if expected['schema_version'] == 4 and not (expected['snapshot_sha256'] == before['snapshot_sha256'] == after['snapshot_sha256']):
        raise ValueError('Persisted inventory profile/snapshot changed across restart')
    return {"result": "PASS", "profile_id": before["profile_id"],
            "job_count": before["job_count"], "source_copy_count": before["source_copy_count"],
            "sha256": before["sha256"],
            **({key: before[key] for key in ('schema_version', 'profile_version', 'snapshot_sha256')}
               if before['schema_version'] == 4 else {}),
            "scope": ("ALL_PERSISTED_JOBS: complete catalogue, routes, every posting/source-copy and immutable raw snapshot; includes hidden, not-interested and blacklisted jobs"
                      if before['schema_version'] == 4 else "Same-profile public job view, application routes, posting source identities and source-copy payload hashes via bounded GET /jobs readback; hidden, not-interested and blacklisted jobs are excluded")}


def verify_recovered_application(request, baseline):
    """Read current durable state and request identity; never queue an unknown intent."""
    prefix = ("/profiles/" + baseline["profile_id"] + "/applications/"
              + baseline["application_id"])
    application = request("GET", prefix)
    if (application.get("state") != "CONFIRMED"
            or application.get("confirmation") != baseline["confirmation"]):
        raise RuntimeError("Baseline application is not the same confirmed mock receipt")
    operation = request("GET", "/operations/" + baseline["operation_id"])
    if operation.get("state") != "COMPLETED":
        raise RuntimeError("Baseline application operation is not completed")
    recovered = request("GET", prefix + "/mock-runs/" + baseline["request_id"])
    if (recovered.get("state") != "COMPLETED"
            or recovered.get("operation_id") != baseline["operation_id"]
            or recovered.get("external_submission_enabled") is not False):
        raise RuntimeError("Baseline explicit mock run was not recovered as completed")
    return prefix


def run(baseline_path, evidence_path, project_name, port, *, operation_timeout_seconds=None):
    project_name = validate_project_name(project_name)
    port = validate_port(port)
    operation_timeout_seconds = resolve_operation_timeout_seconds(operation_timeout_seconds)
    baseline = validate_baseline(json.loads(
        Path(baseline_path).read_text(encoding="utf-8"),
        object_pairs_hook=_unique_json_object))
    config_files = resolve_compose_files()
    initial_targets = preflight_recovery_targets(project_name, port, config_files=config_files)
    api = f"http://127.0.0.1:{port}"
    actions = []
    job_inventory_result = ({"result": "PENDING"} if "job_inventory" in baseline
                            else compare_public_job_inventory(baseline, None, None))
    with httpx.Client(base_url=api, timeout=15, trust_env=False) as client:
        def request(method, path, **kwargs):
            return _request_json(client, method, path, **kwargs)

        def until(predicate):
            deadline = time.monotonic() + DEFAULT_RECOVERY_WAIT_SECONDS
            last_error = None
            while True:
                try:
                    result = predicate()
                    if result:
                        return result
                except (httpx.HTTPError, ValueError) as exc:
                    last_error = type(exc).__name__
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.5, remaining))
            suffix = f" (last error: {last_error})" if last_error is not None else ""
            raise TimeoutError(
                f"Project recovery did not complete within "
                f"{DEFAULT_RECOVERY_WAIT_SECONDS} seconds{suffix}")

        # Validate supplied UI evidence and durable caller identity before stopping anything.
        application_path = verify_recovered_application(request, baseline)
        job_inventory_before = None
        if "job_inventory" in baseline:
            job_inventory_before = collect_baseline_job_inventory(
                lambda path: request("GET", path), baseline)
            compare_public_job_inventory(baseline, job_inventory_before, job_inventory_before)
        health_before = until(lambda: healthy_containers(initial_targets))
        services_to_restore = tuple(
            service for service in RECOVERY_RESTART_SERVICES
            if initial_targets[service]["status"] == "running"
        )
        operation_id = None
        stopped = False
        try:
            compose(project_name, port, "stop", "worker", "source-worker", "company-discovery-worker",
                    "document-worker", "ai-worker", "redis", config_files=config_files)
            stopped = True
            profile = dict(PROFILE, id="recovery-fictional-" + uuid4().hex[:12])
            request("PUT", "/profiles", json=profile)
            queued = request("POST", "/discovery", json={"profile_id": profile["id"]})
            assert queued["state"] == "QUEUED"
            operation_id = _safe_operation_identifier(queued.get("operation_id"))
            if operation_id == "UNKNOWN":
                raise RuntimeError("Queued recovery operation identifier was invalid")
            degraded = client.get("/readiness")
            assert degraded.status_code == 503 and _response_json(degraded)["checks"]["queue"] is False
            def api_is_unhealthy():
                probe = container_health(initial_targets["api"]["container_id"])
                return probe if probe == {"status": "running", "health": "unhealthy"} else False
            health_during_outage = until(api_is_unhealthy)
            actions.append({"action": "Redis disconnected; discovery persisted", "result": "PASS", "operation_id": queued["operation_id"]})
            # --no-deps prevents Compose from helpfully restoring Redis early.
            compose(project_name, port, "up", "-d", "--no-deps", "--no-build", "worker",
                    config_files=config_files)
            initial_worker_restart_count = initial_targets["worker"]["restart_count"]
            until(lambda: worker_restart_count(project_name, port, config_files=config_files)
                  > initial_worker_restart_count)
            compose(project_name, port, "start", "redis", config_files=config_files)
            wait_for_healthy_services(project_name, port, ("redis",), config_files=config_files)
            compose(project_name, port, "start", "worker", "source-worker", "company-discovery-worker",
                    "document-worker", "ai-worker", config_files=config_files)
            wait_for_healthy_services(
                project_name, port, ("worker", "source-worker"), config_files=config_files)
            # Honest budget note: this operation clock starts AFTER the Redis and
            # worker/source-worker health waits above, whereas the old 120-second
            # waiter also contained worker cold start. The effective recovery
            # budget is therefore larger than 120 seconds; the operation default
            # stays 120 (configurable via MJOBS_RECOVERY_OPERATION_TIMEOUT_SECONDS)
            # until state/progress diagnostics show whether failures are stuck or slow.
            wait_for_operation_completion(
                lambda: request("GET", "/operations/" + quote(operation_id, safe="")),
                operation_id,
                timeout_seconds=operation_timeout_seconds,
            )
            until(lambda: client.get("/readiness").status_code == 200)
            actions.append({"action": "Worker supervision and durable outbox recovered after Redis returned", "result": "PASS"})
            restart_recovery_services(project_name, port, config_files=config_files)
            until(lambda: client.get("/readiness").status_code == 200)
            application_path = verify_recovered_application(request, baseline)
            if job_inventory_before is not None:
                job_inventory_after = collect_baseline_job_inventory(
                    lambda path: request("GET", path), baseline)
                job_inventory_result = compare_public_job_inventory(
                    baseline, job_inventory_before, job_inventory_after)
                actions.append({"action": ("Complete ALL_PERSISTED_JOBS catalogue, routes and every source copy matched the baseline and post-restart snapshot"
                                if job_inventory_before['schema_version'] == 4 else "Same-profile canonical jobs, application routes, posting source identities and source-copy payload hashes matched UI baseline and post-restart public readback"),
                                "result": "PASS", "job_count": job_inventory_result["job_count"],
                                "source_copy_count": job_inventory_result["source_copy_count"],
                                "sha256": job_inventory_result["sha256"]})
            else:
                actions.append({"action": "Canonical public jobs/source-copy persistence across restart",
                                "result": "NOT_RUN",
                                "reason": job_inventory_result["reason"]})
            again = request("POST", application_path + "/mock-run", json={
                "submit": True, "request_id": baseline["request_id"],
            })
            if (again.get("operation_id") != baseline["operation_id"]
                    or again.get("state") != "COMPLETED"
                    or again.get("replayed") is not True
                    or again.get("external_submission_enabled") is not False):
                raise RuntimeError("Explicit mock run replay returned an unexpected operation")
            # Verify the restarted mock server's independently persisted receipt.
            receipt = _decode_recovered_receipt(compose(
                project_name, port, "exec", "-T", "api", "python", "-c",
                _RECOVERED_RECEIPT_PROGRAM,
                baseline["application_id"], config_files=config_files))
            assert receipt == baseline["confirmation"] and receipt["submission_count"] == 1
            # Compose up can replace a stopped worker. Reverify the complete
            # project/service/config-file identity before inspecting fresh IDs.
            recovered_targets = preflight_recovery_targets(
                project_name, port, config_files=config_files,
            )
            health_after = until(lambda: healthy_containers(recovered_targets))
            from cli import local_persistence_acceptance as persistence
            persistence_result = persistence.compare_baseline(
                baseline, persistence.observe_http(client, baseline)
                if 'local_persistence' in baseline else None)
            if 'implementation_progress' in baseline:
                progress_result = validate_implementation_progress(baseline['implementation_progress'])
                actions.append({
                    "action": "Implementation progress journal and authoritative checkpoint survived restart",
                    "result": "PASS",
                    "checkpoint": progress_result.get("last_safe_checkpoint"),
                })
            actions.append({"action": "All services restarted; original application, operation and independent receipt survived without another submission", "result": "PASS"})
        except Exception as error:
            if not stopped:
                raise
            operation_state = dict(getattr(error, "operation_state", {}) or {})
            diagnostics_note = "diagnostics could not be captured"
            try:
                if (operation_id is not None and operation_id != "UNKNOWN"
                        and not operation_state.get("state")):
                    try:
                        record = request(
                            "GET", "/operations/" + quote(operation_id, safe=""))
                    except (httpx.HTTPError, ValueError) as exc:
                        operation_state.setdefault(
                            "last_http_error",
                            redact_diagnostic_text(
                                f"{type(exc).__name__}: {exc}", limit=200))
                    else:
                        fresh = _operation_diagnostic_summary(record, operation_id)
                        wait_meta = {
                            key: operation_state[key]
                            for key in ("elapsed_seconds", "timeout_seconds",
                                        "last_http_error", "poll_errors",
                                        "observed_samples",
                                        "last_observed_elapsed_seconds",
                                        "state_history")
                            if key in operation_state
                        }
                        operation_state = {**fresh, **wait_meta}
                if operation_id is not None and operation_id != "UNKNOWN":
                    operation_state.setdefault("operation_id", operation_id)
                document = capture_recovery_diagnostics(
                    project_name, port, config_files=config_files,
                    failure=f"{type(error).__name__}: {error}",
                    operation_state=operation_state,
                    operation_id=operation_id,
                )
                diagnostics_path, write_error = write_recovery_diagnostics(
                    evidence_path, document)
                diagnostics_note = (
                    f"diagnostics saved to {diagnostics_path}"
                    if diagnostics_path is not None
                    else f"diagnostics could not be saved: {write_error}")
            except Exception as diagnostics_error:
                diagnostics_note = (
                    "diagnostics capture failed: "
                    + redact_diagnostic_text(
                        f"{type(diagnostics_error).__name__}: {diagnostics_error}",
                        limit=200))
            if isinstance(error, (OperationRecoveryError, OperationRecoveryTimeout)):
                raise type(error)(
                    f"{error}; {diagnostics_note}",
                    operation_state=operation_state,
                ) from error
            if len(error.args) == 1 and isinstance(error.args[0], str):
                error.args = (f"{error.args[0]}; {diagnostics_note}",)
            elif not error.args:
                error.args = (diagnostics_note,)
            else:
                add_note = getattr(error, "add_note", None)
                if callable(add_note):
                    add_note(diagnostics_note)
            raise
        finally:
            compose(project_name, port, "start", *services_to_restore, config_files=config_files)
    evidence = {"result": "PASS", "timestamp": datetime.now(timezone.utc).isoformat(),
        "command": [sys.executable, "-m", "cli.compose_recovery", "--baseline", str(baseline_path),
                    "--evidence", str(evidence_path), "--project-name", project_name,
                    "--port", str(port)],
        "compose_target": {"project_name": project_name, "port": port,
                           "compose_files": [str(path) for path in config_files],
                           "compose_config_files_label": expected_config_files_label(config_files),
                           "project_directory": str(REPOSITORY_ROOT.resolve()),
                           "profile": "fixture", "services": list(RECOVERY_RESTART_SERVICES)},
        "target": "Project-only PostgreSQL/Redis/RQ/mock persistence and outage recovery", "actions": actions,
        "application_id": baseline["application_id"], "external_submission_enabled": False,
        "local_persistence": persistence_result,
        "public_job_inventory_recovery": job_inventory_result,
        "implementation_progress": (
            validate_implementation_progress(baseline["implementation_progress"])
            if "implementation_progress" in baseline else None
        ),
        "container_health": {"before": health_before, "redis_outage": {"api": health_during_outage},
                             "after": health_after}}
    Path(evidence_path).write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--project-name", required=True, type=validate_project_name)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        port = validate_port(args.port)
    except ValueError as exc:
        parser.error(str(exc))
    run(args.baseline, args.evidence, args.project_name, port)


if __name__ == "__main__":
    main()
