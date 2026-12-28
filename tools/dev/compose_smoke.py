"""One-command local disposable Compose mock end-to-end smoke runner.

Runs the same ``python -m cli.mock_e2e`` entrypoint that hosted
``connected-acceptance.yml`` invokes against a fresh, guard-labelled Compose
project. It never reuses or targets the live ``mjobs-micro`` project, its
containers, its image tag, or its published port.
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from tools import dev_fixture_guard as guard

ROOT = Path(__file__).resolve().parents[2]
PROJECT_PATTERN = guard.PATTERN  # mjobs-fixture-[0-9a-f]{12}
LIVE_PROJECT = "mjobs-micro"
LIVE_PROJECTS = frozenset({LIVE_PROJECT, "mjobs", "mjobs-personal"})
RESERVED_PORTS = frozenset({18700, 18701, 18801})
DEFAULT_TTL_MINUTES = 60
MAX_TTL_MINUTES = 240
E2E_MODULE = "cli.mock_e2e"
DISPOSABLE_IMAGE = "mjobs-local:dev-compose-smoke"
DEFAULT_EVIDENCE_DIR = Path("outputs") / "dev-compose-smoke"
DOCKER_PREFLIGHT_TIMEOUT_SECONDS = 30
STARTUP_TIMEOUT_SECONDS = 900
E2E_TIMEOUT_SECONDS = 600
RESTART_TIMEOUT_SECONDS = 300
READBACK_TIMEOUT_SECONDS = 180
RESTART_RUNTIME_TIMEOUT_SECONDS = 240
RESTART_RUNTIME_POLL_SECONDS = 1.0
MAX_EVIDENCE_BYTES = 2 * 1024 * 1024
RESTART_SERVICES = (
    "postgres", "redis", "mock", "api", "scheduler", "worker",
    "source-worker", "company-discovery-worker", "ai-worker", "document-worker",
)
READINESS_REQUIRED_CHECKS = (
    "configuration", "database", "schema", "queue",
    "worker", "scheduler", "mock",
)
REQUIRED_READINESS_QUEUES = (
    "mjobs-ai", "mjobs-application", "mjobs-company-discovery",
    "mjobs-discovery", "mjobs-document",
)
_RESTART_RUNTIME_FORMAT = (
    '{{index .Config.Labels "com.docker.compose.project"}}|'
    '{{index .Config.Labels "com.docker.compose.service"}}|'
    '{{.Id}}|{{.State.Pid}}|{{.State.Status}}|'
    '{{if .State.Health}}{{.State.Health.Status}}{{end}}|'
    '{{.State.StartedAt}}'
)

_EVIDENCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_EVIDENCE_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}\Z")
_DOCUMENT_KINDS = frozenset({"resume", "cover-letter"})
_DOCUMENT_FORMATS = frozenset({"docx", "pdf", "txt"})

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_MANUAL_REVIEW = 3

SECRET_ENV_NAME = re.compile(r"(PASSWORD|SECRET|TOKEN|KEY|CREDENTIAL|DSN)", re.IGNORECASE)


class SmokeRefusal(RuntimeError):
    """Input, safety boundary, or explicit confirmation refusal."""


class SmokeFailure(RuntimeError):
    """Docker preflight or smoke execution failure."""


def validate_project_name(name: str) -> str:
    """Allow only freshly generated disposable fixture project identities."""
    if not isinstance(name, str) or not name:
        raise SmokeRefusal("Refusing empty Compose project name; use mjobs-fixture-<12 lowercase hex>")
    if name == LIVE_PROJECT:
        raise SmokeRefusal(
            f"Refusing live MJobs Micro project '{LIVE_PROJECT}'; use a fresh mjobs-fixture-<12 hex> project"
        )
    if name in LIVE_PROJECTS:
        raise SmokeRefusal(
            f"Refusing non-disposable Compose project '{name}'; use mjobs-fixture-<12 lowercase hex>"
        )
    if not PROJECT_PATTERN.fullmatch(name):
        raise SmokeRefusal(
            "Refusing non-allowlisted Compose project name; expected mjobs-fixture-<12 lowercase hex>"
        )
    return name


def resolve_project_name(requested: str | None) -> str:
    # An inherited COMPOSE_PROJECT_NAME is never adopted; it could name the live stack.
    name = requested if requested is not None else f"mjobs-fixture-{secrets.token_hex(6)}"
    return validate_project_name(name)


def choose_free_port() -> int:
    for _ in range(64):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            port = int(server.getsockname()[1])
        if 1024 <= port <= 65535 and port not in RESERVED_PORTS:
            return port
    raise SmokeFailure("Could not reserve a free loopback port outside MJobs default/live ports")


def validate_port(port: int) -> int:
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        raise SmokeRefusal("Port must be an integer from 1024 to 65535")
    if port in RESERVED_PORTS:
        raise SmokeRefusal(
            f"Refusing reserved MJobs default/live port {port}; omit --port for a separate free loopback port"
        )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        try:
            server.bind(("127.0.0.1", port))
        except OSError:
            raise SmokeRefusal(f"Port {port} is already in use on loopback") from None
    return port


def validate_ttl_minutes(value: int) -> int:
    if not isinstance(value, int) or not 1 <= value <= MAX_TTL_MINUTES:
        raise SmokeRefusal(f"TTL must be between 1 and {MAX_TTL_MINUTES} minutes")
    return value


def default_evidence_path(project: str) -> Path:
    return ROOT / DEFAULT_EVIDENCE_DIR / f"{project}.json"


def resolve_evidence_path(value: str | None, project: str) -> Path:
    if value is None:
        return default_evidence_path(project)
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def build_e2e_command(port: int, evidence: Path) -> list[str]:
    """Reuse the hosted-CI mock end-to-end entrypoint."""
    return [
        sys.executable,
        "-m",
        E2E_MODULE,
        "--api",
        f"http://127.0.0.1:{port}",
        "--evidence",
        str(evidence),
    ]


def evidence_baseline(evidence: Path) -> bytes | None:
    """Reject unsafe evidence paths and retain bounded prior bytes for freshness."""
    if evidence.is_symlink() or (evidence.exists() and not evidence.is_file()):
        raise SmokeFailure("Evidence path must be a regular file path")
    if not evidence.exists():
        return None
    try:
        if evidence.stat().st_size > MAX_EVIDENCE_BYTES:
            return b""
        return evidence.read_bytes()
    except OSError:
        raise SmokeFailure("Existing evidence file could not be read") from None


def validate_mock_evidence(document: object) -> dict:
    """Require the bounded PASS evidence emitted by the mock end-to-end step."""
    if not isinstance(document, dict):
        raise SmokeFailure("Mock end-to-end evidence must be a JSON object")
    if document.get("result") != "PASS":
        raise SmokeFailure("Mock end-to-end evidence does not report PASS")
    if document.get("external_submission_enabled") is not False:
        raise SmokeFailure(
            "Mock end-to-end evidence does not prove external submission disabled"
        )
    for field in ("profile_id", "application_id", "operation_id"):
        value = document.get(field)
        if not isinstance(value, str) or _EVIDENCE_ID.fullmatch(value) is None:
            raise SmokeFailure(f"Mock end-to-end evidence has an invalid {field}")
    if type(document.get("canonical_jobs")) is not int or document["canonical_jobs"] < 1:
        raise SmokeFailure("Mock end-to-end evidence has an invalid canonical job count")
    confirmation = document.get("confirmation")
    if (not isinstance(confirmation, dict)
            or confirmation.get("application_id") != document["application_id"]
            or type(confirmation.get("submission_count")) is not int
            or confirmation["submission_count"] != 1):
        raise SmokeFailure(
            "Mock end-to-end evidence does not contain one matching mock confirmation"
        )
    for field in ("receipt", "reference_number", "confirmation_url"):
        value = confirmation.get(field)
        if not isinstance(value, str) or not value or len(value) > 2000:
            raise SmokeFailure(
                f"Mock end-to-end evidence confirmation is missing {field}"
            )
    documents = document.get("documents")
    if not isinstance(documents, list) or len(documents) != 2:
        raise SmokeFailure(
            "Mock end-to-end evidence does not contain two generated documents"
        )
    kinds = set()
    for row in documents:
        if not isinstance(row, dict):
            raise SmokeFailure("Mock end-to-end evidence has an invalid document row")
        kind = row.get("kind")
        if kind not in _DOCUMENT_KINDS or kind in kinds:
            raise SmokeFailure("Mock end-to-end evidence has an invalid document kind")
        kinds.add(kind)
        if (not isinstance(row.get("id"), str)
                or _EVIDENCE_ID.fullmatch(row["id"]) is None):
            raise SmokeFailure("Mock end-to-end evidence has an invalid document id")
        digests = row.get("sha256")
        if (not isinstance(digests, dict) or set(digests) != _DOCUMENT_FORMATS
                or any(not isinstance(value, str)
                       or _EVIDENCE_SHA256.fullmatch(value) is None
                       for value in digests.values())):
            raise SmokeFailure(
                "Mock end-to-end evidence document digests are incomplete"
            )
    if kinds != _DOCUMENT_KINDS:
        raise SmokeFailure("Mock end-to-end evidence document kinds are incomplete")
    return document


def load_mock_evidence(evidence: Path, *, previous_bytes: bytes | None = None) -> dict:
    """Read fresh bounded evidence and refuse missing, stale or invalid output."""
    if evidence.is_symlink() or (evidence.exists() and not evidence.is_file()):
        raise SmokeFailure("Evidence path must be a regular file path")
    if not evidence.exists():
        if previous_bytes is not None:
            raise SmokeFailure("Mock end-to-end step did not write fresh evidence")
        raise SmokeFailure("Mock end-to-end step did not write evidence JSON")
    try:
        size = evidence.stat().st_size
    except OSError:
        raise SmokeFailure("Mock end-to-end evidence could not be read") from None
    if size == 0 or size > MAX_EVIDENCE_BYTES:
        raise SmokeFailure("Mock end-to-end evidence is empty or too large")
    try:
        data = evidence.read_bytes()
    except OSError:
        raise SmokeFailure("Mock end-to-end evidence could not be read") from None
    if not data or len(data) > MAX_EVIDENCE_BYTES or len(data) != size:
        raise SmokeFailure("Mock end-to-end evidence is empty or too large")
    if previous_bytes is not None and data == previous_bytes:
        raise SmokeFailure("Mock end-to-end step did not write fresh evidence")
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise SmokeFailure("Mock end-to-end evidence is not valid JSON") from None
    return validate_mock_evidence(document)


def _quote(value: str) -> str:
    return quote(value, safe="")


@contextmanager
def fixture_http(port: int):
    """Bound loopback JSON requests to the restarted disposable fixture API."""
    import httpx

    with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=15.0,
            trust_env=False, follow_redirects=False) as client:
        def request(method: str, path: str, payload=None) -> dict:
            try:
                response = client.request(
                    method, path,
                    json=payload if payload is not None else None,
                )
            except httpx.HTTPError:
                raise SmokeFailure("Fixture restart readback request failed") from None
            if response.status_code not in (200, 202):
                raise SmokeFailure(
                    "Fixture restart readback request failed with status "
                    + str(response.status_code)
                )
            try:
                value = response.json()
            except ValueError:
                raise SmokeFailure(
                    "Fixture restart readback response was not JSON"
                ) from None
            if not isinstance(value, dict):
                raise SmokeFailure(
                    "Fixture restart readback response was not a JSON object"
                )
            return value

        yield request


def validate_restart_readiness(payload: object) -> dict:
    """Require fresh positive browser-worker, scheduler and mock readiness checks."""
    if not isinstance(payload, dict) or payload.get("status") != "ready":
        raise SmokeFailure("Restarted fixture API did not report ready status")
    checks = payload.get("checks")
    workers = checks.get("workers") if isinstance(checks, dict) else None
    if (not isinstance(checks, dict)
            or any(checks.get(name) is not True
                   for name in READINESS_REQUIRED_CHECKS)
            or not isinstance(workers, dict) or not workers
            or any(workers.get(queue) is not True
                   for queue in REQUIRED_READINESS_QUEUES)
            or any(value is not True for value in workers.values())):
        raise SmokeFailure(
            "Restarted fixture readiness did not prove every configuration, "
            "database, schema, queue, browser worker, scheduler and mock check"
        )
    return payload


def wait_for_restart_ready(port: int, *, timeout: int = READBACK_TIMEOUT_SECONDS) -> dict:
    """Wait for the restarted disposable fixture API readiness contract."""
    import httpx

    deadline = time.monotonic() + timeout
    with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=5.0,
            trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                response = client.get("/readiness")
                if response.status_code == 200:
                    payload = response.json()
                    if isinstance(payload, dict) and payload.get("status") == "ready":
                        return validate_restart_readiness(payload)
            except (httpx.HTTPError, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise SmokeFailure(
                    f"Restarted fixture API was not ready within {timeout} seconds"
                )
            time.sleep(0.5)


def capture_restart_runtime(project: str, env: dict[str, str]) -> dict[str, dict]:
    """Read exact container identity, health and start time for restarted services."""
    raw_ids = guard.docker(
        *guard.compose_args(project),
        "ps", "--all", "-q", *RESTART_SERVICES,
        env=env, timeout=DOCKER_PREFLIGHT_TIMEOUT_SECONDS,
    )
    ids = raw_ids.split()
    if (not ids or len(ids) > len(RESTART_SERVICES)
            or len(set(ids)) != len(ids)
            or any(_CONTAINER_ID.fullmatch(value) is None for value in ids)):
        raise SmokeFailure("Restarted fixture container inventory is incomplete or malformed")
    lines = guard.docker(
        "inspect", "--format", _RESTART_RUNTIME_FORMAT, *ids,
        env=env, timeout=DOCKER_PREFLIGHT_TIMEOUT_SECONDS,
    ).splitlines()
    if len(lines) != len(ids):
        raise SmokeFailure("Restarted fixture container inspection was incomplete")
    services = {}
    for line in lines:
        fields = line.split("|")
        if len(fields) != 7:
            raise SmokeFailure("Restarted fixture container state was malformed")
        owner, service, container_id, pid_text, state, health, started_at = fields
        if (owner != project or service not in RESTART_SERVICES or service in services
                or _CONTAINER_ID.fullmatch(container_id) is None
                or not pid_text.isdigit() or not 0 <= int(pid_text) <= 2**31 - 1
                or state not in {"created", "running", "paused", "restarting", "exited", "dead"}
                or health not in {"", "starting", "healthy", "unhealthy"}
                or guard.docker_timestamp_epoch(started_at) is None):
            raise SmokeFailure(
                "Restarted fixture container identity, ownership or state was invalid"
            )
        services[service] = {
            "container_id": container_id,
            "pid": int(pid_text),
            "state": state,
            "health": health,
            "started_at": started_at,
        }
    if set(services) != set(RESTART_SERVICES):
        raise SmokeFailure("Restarted fixture service inventory is incomplete")
    return services


def wait_for_restarted_runtime(project: str, env: dict[str, str],
                               before: dict[str, dict], *,
                               timeout: float | None = None,
                               interval: float | None = None) -> dict:
    """Require every restarted service to be healthy with changed runtime identity."""
    if timeout is None:
        timeout = RESTART_RUNTIME_TIMEOUT_SECONDS
    if interval is None:
        interval = RESTART_RUNTIME_POLL_SECONDS
    deadline = time.monotonic() + timeout
    last_problem = "restart runtime identity was not observed"
    while True:
        try:
            after = capture_restart_runtime(project, env)
        except (SmokeFailure, RuntimeError, ValueError) as exc:
            last_problem = str(exc)
            after = None
        if after is not None:
            checks = {}
            problems = []
            for service in RESTART_SERVICES:
                previous = before[service]
                current = after[service]
                changed = (
                    current["container_id"] != previous["container_id"]
                    or current["pid"] != previous["pid"]
                    or current["started_at"] != previous["started_at"]
                )
                checks[service] = {
                    "state": current["state"],
                    "health": current["health"],
                    "runtime_identity_changed": changed,
                    "started_at": current["started_at"],
                }
                if current["state"] != "running":
                    problems.append(f"{service} state {current['state']}")
                elif current["health"] != "healthy":
                    problems.append(
                        f"{service} health {current['health'] or 'missing'}"
                    )
                elif not changed:
                    problems.append(f"{service} runtime identity unchanged")
            if not problems:
                return checks
            last_problem = "; ".join(problems)
        if time.monotonic() >= deadline:
            raise SmokeFailure(
                "Restarted fixture services did not prove fresh healthy runtime identities: "
                + last_problem
            )
        time.sleep(interval)


def write_evidence_atomic(evidence: Path, document: dict) -> None:
    """Publish complete post-restart evidence only after every check succeeds."""
    if evidence.is_symlink() or (evidence.exists() and not evidence.is_file()):
        raise SmokeFailure("Evidence path must be a regular file path")
    temporary = evidence.with_name(
        evidence.name + ".tmp-" + secrets.token_hex(4)
    )
    try:
        temporary.write_text(
            json.dumps(document, indent=2) + "\n", encoding="utf-8",
        )
        temporary.replace(evidence)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise SmokeFailure(
            "Restart readback could not be recorded in evidence JSON"
        ) from None


def verify_restart_readback(request, evidence: dict, *, request_id: str) -> dict:
    """Read the persisted mock flow back through the restarted public API."""
    evidence = validate_mock_evidence(evidence)
    if not isinstance(request_id, str) or _EVIDENCE_ID.fullmatch(request_id) is None:
        raise SmokeFailure("Restart readback request identity is invalid")
    health = request("GET", "/health")
    if (health.get("status") != "ok"
            or health.get("operation_mode") != "FIXTURE"
            or health.get("external_submission_enabled") is not False):
        raise SmokeFailure(
            "Restarted fixture health does not prove FIXTURE mode with external submission disabled"
        )
    settings = request("GET", "/settings")
    if (settings.get("operation_mode") != "FIXTURE"
            or settings.get("external_submission_enabled") is not False):
        raise SmokeFailure(
            "Restarted fixture settings do not prove FIXTURE mode with external submission disabled"
        )
    profile_id = evidence["profile_id"]
    application_id = evidence["application_id"]
    operation_id = evidence["operation_id"]
    profile = request("GET", "/profiles/" + _quote(profile_id))
    if profile.get("id") != profile_id:
        raise SmokeFailure("Restarted fixture profile readback mismatch")
    jobs = request("GET", "/jobs?profile_id=" + _quote(profile_id))
    rows = jobs.get("jobs")
    if not isinstance(rows, list) or len(rows) != evidence["canonical_jobs"]:
        raise SmokeFailure("Restarted fixture job inventory changed across restart")
    application_path = (
        "/profiles/" + _quote(profile_id) + "/applications/" + _quote(application_id)
    )
    application = request("GET", application_path)
    if (application.get("id") != application_id
            or application.get("profile_id") != profile_id
            or application.get("state") != "CONFIRMED"
            or application.get("confirmation") != evidence["confirmation"]):
        raise SmokeFailure(
            "Restarted fixture application does not retain the confirmed mock receipt"
        )
    operation = request("GET", "/operations/" + _quote(operation_id))
    if operation.get("state") != "COMPLETED":
        raise SmokeFailure(
            "Restarted fixture completed application operation was not durable"
        )
    documents = request("GET", application_path + "/documents").get("documents")
    if not isinstance(documents, list) or len(documents) != 2:
        raise SmokeFailure(
            "Restarted fixture document readback is incomplete"
        )
    expected = {row["kind"]: row for row in evidence["documents"]}
    actual = {}
    for row in documents:
        if not isinstance(row, dict):
            raise SmokeFailure("Restarted fixture document row is invalid")
        kind = row.get("kind")
        if kind not in expected or kind in actual:
            raise SmokeFailure("Restarted fixture document kinds are invalid")
        actual[kind] = row
    if set(actual) != set(expected):
        raise SmokeFailure("Restarted fixture document kinds are incomplete")
    summaries = []
    for kind, wanted in expected.items():
        row = actual[kind]
        if (row.get("id") != wanted.get("id")
                or row.get("version") != wanted.get("version")
                or row.get("profile_id") != profile_id
                or row.get("application_id") != application_id
                or row.get("sha256") != wanted.get("sha256")):
            raise SmokeFailure(
                "Restarted fixture document identity, ownership or digests changed"
            )
        summaries.append({
            "id": row["id"], "kind": kind, "sha256": row["sha256"],
        })
    duplicate = request("POST", application_path + "/mock-run", {"submit": True})
    if (duplicate.get("operation_id") != operation_id
            or duplicate.get("state") != "COMPLETED"):
        raise SmokeFailure(
            "Restarted fixture duplicate mock run did not reuse the completed operation"
        )
    after = request("GET", application_path)
    confirmation = after.get("confirmation")
    if (after.get("state") != "CONFIRMED"
            or not isinstance(confirmation, dict)
            or confirmation.get("submission_count") != 1
            or confirmation != evidence["confirmation"]):
        raise SmokeFailure(
            "Restarted fixture duplicate request changed the confirmed mock state"
        )
    check = request(
        "POST", application_path + "/confirmation-check",
        {"request_id": request_id},
    )
    receipt_confirmation = check.get("confirmation")
    if (check.get("status") != "CONFIRMED"
            or check.get("application_state") != "CONFIRMED"
            or check.get("provider_receipt_verified") is not True
            or not isinstance(receipt_confirmation, dict)
            or receipt_confirmation.get("reference_number")
            != evidence["confirmation"]["reference_number"]):
        raise SmokeFailure(
            "Restarted fixture read-only receipt check did not verify the persisted mock receipt"
        )
    return {
        "result": "PASS",
        "profile_id": profile_id,
        "application_id": application_id,
        "operation_id": operation_id,
        "state": "CONFIRMED",
        "submission_count": 1,
        "documents": sorted(summaries, key=lambda row: row["kind"]),
        "duplicate_operation_id": duplicate["operation_id"],
        "confirmation_reference": receipt_confirmation["reference_number"],
        "provider_receipt_verified": True,
        "confirmation_check_status": check["status"],
    }


def _secret_values(env: dict[str, str]) -> list[str]:
    values = {
        env.get("POSTGRES_PASSWORD", ""),
        env.get("MJOBS_CREDENTIAL_ENCRYPTION_KEY", ""),
        env.get("MJOBS_DEV_GUARD_TOKEN", ""),
    }
    for key, value in env.items():
        if SECRET_ENV_NAME.search(key) and isinstance(value, str) and len(value) >= 6:
            values.add(value)
    return sorted((value for value in values if value), key=len, reverse=True)


def redact(text: str, secret_values: list[str]) -> str:
    for value in secret_values:
        text = text.replace(value, "[redacted]")
    return text


def docker_preflight() -> None:
    try:
        guard.docker("info", "--format", "{{.ServerVersion}}",
                     timeout=DOCKER_PREFLIGHT_TIMEOUT_SECONDS)
        guard.docker("compose", "version", "--short",
                     timeout=DOCKER_PREFLIGHT_TIMEOUT_SECONDS)
    except RuntimeError:
        raise SmokeFailure(
            "Docker daemon or Compose CLI is unavailable or not permitted; refusing before starting containers"
        ) from None


def _spawn_watchdog(project: str, token: str, expiry: int):
    return guard.spawn_watchdog(project, token, expiry, recovery_mode=False)


def _cleanup_after_run(project: str, token: str, env: dict[str, str], *,
                       up_succeeded: bool, up_started_at: float | None = None) -> str | None:
    """Verify ownership and remove only this disposable project.

    When ``compose up`` failed before any container existed, the guard removes
    only the strict-name, Compose-labelled volumes/networks this run created for
    this exact project. Returns None when cleanup is proven (or when a failed
    startup left no resources at all), otherwise a bounded sanitized reason.
    """
    try:
        guard.cleanup(
            project, token, env=env,
            failed_start_since=None if up_succeeded else up_started_at,
        )
        return None
    except (RuntimeError, ValueError) as exc:
        message = str(exc)
        if not up_succeeded and up_started_at is None and "No labelled containers" in message:
            try:
                resources = guard.project_resources(project, env=env)
            except (RuntimeError, ValueError):
                return message
            if not any(resources.values()):
                return None
        return message


def run(args: argparse.Namespace) -> int:
    if not args.yes:
        raise SmokeRefusal(
            "Refusing to start a local Docker Compose fixture without explicit --yes"
        )
    project = resolve_project_name(args.project_name)
    port = validate_port(args.port) if args.port is not None else choose_free_port()
    ttl_minutes = validate_ttl_minutes(args.ttl_minutes)
    evidence = resolve_evidence_path(args.evidence, project)
    previous_evidence = evidence_baseline(evidence)
    staging_evidence = evidence.with_name(
        evidence.name + ".partial-" + secrets.token_hex(4)
    )
    started_at = time.monotonic()

    docker_preflight()
    token = secrets.token_hex(16)
    expiry = int(time.time()) + ttl_minutes * 60
    env = guard.fixture_environment(project, token, expiry, port)
    env.pop("COMPOSE_ENV_FILES", None)
    # Never build or retag the live mjobs-micro image tag.
    env["MJOBS_IMAGE"] = DISPOSABLE_IMAGE
    secret_values = _secret_values(env)

    existing = guard.project_resources(project, env=env)
    if any(existing.values()):
        raise SmokeFailure(
            f"Compose project {project} already has existing resources; refusing to reuse or remove it"
        )

    print(f"Compose smoke project: {project}", flush=True)
    print(f"Compose smoke API port: 127.0.0.1:{port}", flush=True)
    print(f"Compose smoke evidence: {display_path(evidence)}", flush=True)

    status = EXIT_OK
    error_message: str | None = None
    cleanup_failed = False
    up_succeeded = False
    up_attempted = False
    up_started_at: float | None = None
    watchdog = None
    elapsed = 0.0
    try:
        watchdog = _spawn_watchdog(project, token, expiry)
        build_flag = "--no-build" if args.no_build else "--build"
        up_attempted = True
        up_started_at = time.time()
        guard.docker(
            *guard.compose_args(project),
            "up",
            "--detach",
            "--wait",
            "--wait-timeout",
            "180",
            build_flag,
            env=env,
            timeout=STARTUP_TIMEOUT_SECONDS,
        )
        up_succeeded = True
        try:
            evidence.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise SmokeFailure(
                f"Evidence directory could not be created: {display_path(evidence.parent)}"
            ) from None
        command = build_e2e_command(port, staging_evidence)
        try:
            result = subprocess.run(
                command,
                cwd=ROOT,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=E2E_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SmokeFailure(
                f"Mock end-to-end step exceeded {E2E_TIMEOUT_SECONDS} seconds"
            ) from None
        except OSError:
            raise SmokeFailure("Mock end-to-end entrypoint could not be started") from None
        if result.stdout:
            print(redact(result.stdout, secret_values), end="", flush=True)
        if result.stderr:
            print(redact(result.stderr, secret_values), end="", file=sys.stderr, flush=True)
        if result.returncode != 0:
            raise SmokeFailure(
                f"Mock end-to-end step failed with exit status {result.returncode}"
            )
        evidence_document = load_mock_evidence(
            staging_evidence, previous_bytes=previous_evidence,
        )
        runtime_before = capture_restart_runtime(project, env)
        try:
            guard.docker(
                *guard.compose_args(project),
                "restart",
                *RESTART_SERVICES,
                env=env,
                timeout=RESTART_TIMEOUT_SECONDS,
            )
        except RuntimeError:
            raise SmokeFailure("Fixture service restart failed") from None
        runtime_checks = wait_for_restarted_runtime(
            project, env, runtime_before,
        )
        readiness = wait_for_restart_ready(port)
        readback_request_id = "compose-smoke-readback-" + secrets.token_hex(4)
        with fixture_http(port) as request:
            readback = verify_restart_readback(
                request, evidence_document, request_id=readback_request_id,
            )
        readiness_checks = (
            readiness.get("checks") if isinstance(readiness, dict) else None
        )
        evidence_document["restart_readback"] = {
            **readback,
            "restarted_services": list(RESTART_SERVICES),
            "service_runtime": runtime_checks,
            "readiness": {
                "status": (
                    readiness.get("status") if isinstance(readiness, dict) else None
                ),
                "db_backend": (
                    readiness.get("db_backend") if isinstance(readiness, dict) else None
                ),
                "checks": (
                    readiness_checks if isinstance(readiness_checks, dict) else {}
                ),
            },
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        write_evidence_atomic(evidence, evidence_document)
        print(
            "Restart readback PASS: persisted mock confirmation, documents and "
            "duplicate protection verified after service restart",
            flush=True,
        )
    except SmokeFailure as exc:
        status = EXIT_FAILED
        error_message = redact(str(exc), secret_values)
    except KeyboardInterrupt:
        status = 130
        error_message = "Interrupted"
    except (RuntimeError, ValueError, OSError) as exc:
        status = EXIT_FAILED
        error_message = redact(str(exc), secret_values)
    finally:
        try:
            staging_evidence.unlink(missing_ok=True)
        except OSError:
            pass
        if up_attempted:
            cleanup_error = _cleanup_after_run(
                project, token, env, up_succeeded=up_succeeded,
                up_started_at=up_started_at,
            )
            if cleanup_error is None:
                print(f"Disposed disposable Compose project {project}", flush=True)
            else:
                cleanup_failed = True
                print(
                    f"MANUAL_REVIEW_REQUIRED cleanup not proven for project={project}: "
                    f"{redact(cleanup_error, secret_values)}",
                    file=sys.stderr,
                    flush=True,
                )
            if not cleanup_failed and watchdog is not None:
                try:
                    if watchdog.poll() is None:
                        watchdog.terminate()
                except OSError:
                    pass
        elapsed = time.monotonic() - started_at
        if cleanup_failed:
            status = EXIT_MANUAL_REVIEW
        if status == EXIT_OK and error_message is None:
            print(
                f"Compose smoke PASS: project={project} port={port} "
                f"evidence={display_path(evidence)} runtime={elapsed:.1f}s",
                flush=True,
            )
        elif error_message is not None:
            print(
                f"Compose smoke failed: {error_message} (runtime {elapsed:.1f}s)",
                file=sys.stderr,
                flush=True,
            )
    return status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Required confirmation to start a disposable local Docker Compose fixture project",
    )
    parser.add_argument(
        "--project-name",
        help="Disposable project name; must match mjobs-fixture-<12 lowercase hex>",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="Loopback API port (1024-65535; separate from reserved 18700/18701/18801). "
             "Default: free ephemeral port",
    )
    parser.add_argument(
        "--evidence",
        help="Evidence JSON path (default: outputs/dev-compose-smoke/<project>.json)",
    )
    parser.add_argument(
        "--ttl-minutes",
        type=int,
        default=DEFAULT_TTL_MINUTES,
        help=f"Watchdog cleanup TTL in minutes, 1-{MAX_TTL_MINUTES} (default {DEFAULT_TTL_MINUTES})",
    )
    parser.add_argument(
        "--no-build",
        action="store_true",
        help="Reuse the existing disposable local image instead of building (hosted CI builds)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except SmokeRefusal as exc:
        print(f"Compose smoke refused: {exc}", file=sys.stderr, flush=True)
        return EXIT_USAGE
    except (SmokeFailure, RuntimeError, ValueError, OSError) as exc:
        print(f"Compose smoke failed: {exc}", file=sys.stderr, flush=True)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
