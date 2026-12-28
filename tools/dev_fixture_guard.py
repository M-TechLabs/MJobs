"""Bounded, disposable MJobs Compose fixtures; never targets production stacks.

Only projects created by this tool carry its ownership label and are eligible for
cleanup. Unlabelled legacy fixtures, personal stacks and production are untouched.
"""
import argparse
import base64
import enum
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from collections import defaultdict
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.yml"
OVERRIDE = ROOT / "compose.dev-fixture.yml"
RECOVERY_OVERRIDE = ROOT / "compose.dev-fixture-recovery.yml"
PATTERN = re.compile(r"mjobs-fixture-[0-9a-f]{12}\Z")
TOKEN_LABEL = "com.mjobs.dev.guard"
EXPIRY_LABEL = "com.mjobs.dev.expires"
MODE_LABEL = "com.mjobs.dev.guard.mode"
RECOVERY_MODE = "recovery"
RECOVERY_MOCK_SCENARIOS = ("baseline", "native-greenhouse", "native-lever")
IMAGE_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}\Z")
IMAGE_REF_PATTERN = re.compile(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
DOCKER_CONTEXT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
RECOVERY_ENV_ROOT = Path(tempfile.gettempdir()) / "mjobs-dev-fixture-guard"
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
COMPOSE_VOLUME_LABEL = "com.docker.compose.volume"
COMPOSE_NETWORK_LABEL = "com.docker.compose.network"
# Docker clocks and this process share a host; allow only a small skew when proving
# that a failed-start resource was created by the run that is cleaning it up.
FAILED_START_CLOCK_SLACK_SECONDS = 5
DOCKER_TIMESTAMP_PATTERN = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?")
# Fixed allowlisted daemon failure classes. Raw stderr is never echoed.
DOCKER_FAILURE_CAUSES = (
    ("all predefined address pools have been fully subnetted", "docker-address-pools-exhausted"),
)
SERVICES = frozenset({
    "postgres", "redis", "migrate", "api", "mock", "worker", "scheduler",
    "source-worker", "company-discovery-worker", "ai-worker", "document-worker",
})
VOLUMES = frozenset({
    "database", "queue", "documents", "mock-receipts",
    "runtime-database", "migration-backups",
})
NETWORKS = frozenset({"private", "ui", "source-egress"})
DOCKER_ENV_KEYS = (
    "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC",
    "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMW6432",
    "DOCKER_CONFIG",
)
RECOVERY_ENV_VALUES = {
    "MJOBS_COMPOSE_MOCK": "1",
    "MJOBS_OPERATION_MODE": "FIXTURE",
    "MJOBS_BROWSER_PROFILE": "default",
    "MJOBS_EXTERNAL_SUBMISSIONS_ENABLED": "0",
    "MJOBS_EXTERNAL_SUBMISSION_ENABLED": "0",
    "MJOBS_PUBLIC_HOST": "",
    "MJOBS_DEPLOY_SHA": "",
    "MJOBS_NOTIFICATIONS_ENABLED": "0",
    "MJOBS_OLLAMA_BASE_URL": "http://127.0.0.1:9",
    "MJOBS_OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
    "MJOBS_OPENAI_API_KEY": "",
    "MJOBS_OPENAI_COMPATIBLE_BASE_URL": "http://127.0.0.1:9/v1",
    "MJOBS_OPENAI_COMPATIBLE_API_KEY": "",
    "MJOBS_LOCAL_AI_BASE_URL": "http://127.0.0.1:9/v1",
    "MJOBS_LOCAL_AI_API_KEY": "",
    "MJOBS_AZURE_OPENAI_BASE_URL": "http://127.0.0.1:9",
    "MJOBS_AZURE_OPENAI_API_KEY": "",
    "OPENAI_API_KEY": "",
    "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
    "AZURE_OPENAI_API_KEY": "",
    "AZURE_OPENAI_ENDPOINT": "http://127.0.0.1:9",
}


def recovery_synthetic_credentials(token):
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid disposable fixture token")
    key = bytes.fromhex(token)
    password = hmac.new(key, b"mjobs-fixture-postgres", hashlib.sha256).digest()[:24]
    vault_key = hmac.new(key, b"mjobs-fixture-vault", hashlib.sha256).digest()
    return {
        "POSTGRES_PASSWORD": base64.urlsafe_b64encode(password).decode("ascii").rstrip("="),
        "MJOBS_CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(vault_key).decode("ascii"),
    }


def docker(*args, env=None, timeout=90):
    try:
        result = subprocess.run(
            ["docker", *args], cwd=ROOT, env=env,
            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Docker command could not complete") from exc
    if result.returncode:
        stderr = (result.stderr or "").lower()
        cause = next((label for phrase, label in DOCKER_FAILURE_CAUSES if phrase in stderr), None)
        suffix = f"; cause={cause}" if cause else ""
        raise RuntimeError(
            f"Docker command failed ({result.returncode}); stderr omitted{suffix}"
        )
    return result.stdout.strip()


def containers(project=None, running=False, env=None):
    filters = ["--filter", f"label={PROJECT_LABEL}"]
    if project is not None:
        filters = ["--filter", f"label={PROJECT_LABEL}={project}"]
    ids = docker("ps", "-q" if running else "-aq", *filters, env=env).split()
    if not ids:
        return []
    lines = docker("inspect", "--format", "{{json .Config.Labels}}", *ids, env=env).splitlines()
    if len(lines) != len(ids):
        raise RuntimeError("Container inspection count mismatch")
    labels = [json.loads(line) for line in lines]
    if any(not isinstance(row, dict) for row in labels):
        raise RuntimeError("Container labels were unavailable")
    return labels


def project_resources(project, env=None):
    return {
        "containers": containers(project, env=env),
        "volumes": docker("volume", "ls", "-q", "--filter",
                          f"label={PROJECT_LABEL}={project}", env=env).splitlines(),
        "networks": docker("network", "ls", "-q", "--filter",
                           f"label={PROJECT_LABEL}={project}", env=env).splitlines(),
    }


def compose_files(recovery_mode=False):
    """Return the only supported ordered Compose file list for each mode."""
    files = (COMPOSE, OVERRIDE, RECOVERY_OVERRIDE) if recovery_mode else (COMPOSE, OVERRIDE)
    return tuple(str(path.resolve()) for path in files)


def inspect_resources(kind, project=None, recovery_mode=False, include_named=False, env=None):
    if kind not in ("volume", "network"):
        raise ValueError("Unsupported fixture resource type")
    filters = ["--filter", f"label={PROJECT_LABEL}"]
    if project is not None:
        filters = ["--filter", f"label={PROJECT_LABEL}={project}"]
    if recovery_mode:
        filters.extend(["--filter", f"label={MODE_LABEL}={RECOVERY_MODE}"])
    ids = docker(kind, "ls", "-q", *filters, env=env).split()
    if project is not None and include_named:
        named = docker(kind, "ls", "-q", "--filter", f"name={project}_", env=env).split()
        ids = list(dict.fromkeys([*ids, *named]))
    if not ids:
        return []
    lines = docker(kind, "inspect", "--format", "{{json .}}", *ids, env=env).splitlines()
    if len(lines) != len(ids):
        raise RuntimeError(f"{kind} inspection count mismatch")
    rows = [json.loads(line) for line in lines]
    if any(not isinstance(row, dict) or not isinstance(row.get("Labels"), dict)
           for row in rows):
        raise RuntimeError(f"{kind} labels were unavailable")
    return rows


def recovery_env_path(project):
    if not PATTERN.fullmatch(project):
        raise ValueError("Not an isolated MJobs fixture project")
    return RECOVERY_ENV_ROOT / f"{project}.env"


def validate_recovery_dotenv_values(project, token, expiry, values):
    expected = {
        "MJOBS_DEV_GUARD_TOKEN": token,
        "MJOBS_DEV_GUARD_EXPIRES": str(expiry),
        **recovery_synthetic_credentials(token),
    }
    image_ref = values.get("MJOBS_RECOVERY_IMAGE_REF", "")
    image_id = values.get("MJOBS_RECOVERY_IMAGE_ID", "")
    context = values.get("MJOBS_RECOVERY_DOCKER_CONTEXT", "")
    endpoint = values.get("MJOBS_RECOVERY_DOCKER_ENDPOINT", "")
    if (set(values) != set(recovery_dotenv_values({}))
            or any(values.get(key) != value for key, value in expected.items())
            or any(values.get(key) != value for key, value in RECOVERY_ENV_VALUES.items())
            or values.get("MJOBS_MOCK_SCENARIO") not in RECOVERY_MOCK_SCENARIOS
            or not IMAGE_REF_PATTERN.fullmatch(image_ref)
            or not IMAGE_ID_PATTERN.fullmatch(image_id)
            or values.get("MJOBS_IMAGE") != image_id
            or not DOCKER_CONTEXT_PATTERN.fullmatch(context)
            or normalize_local_docker_endpoint(endpoint) != endpoint):
        raise RuntimeError("Refusing recovery: controlled dotenv identity is invalid")


def recovery_environment_file(project, token, expiry, environment=None):
    """Create or verify the private synthetic dotenv shared by recovery lifecycle commands."""
    path = recovery_env_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError("Refusing cleanup: recovery dotenv is not a regular file")
    if path.exists():
        values = read_recovery_dotenv(path)
        validate_recovery_dotenv_values(project, token, expiry, values)
        if environment is not None and values != recovery_dotenv_values(environment):
            raise RuntimeError("Refusing recovery: controlled dotenv differs from admitted environment")
        return path

    if environment is None:
        raise RuntimeError("Refusing recovery: controlled dotenv is missing")
    values = recovery_dotenv_values(environment)
    validate_recovery_dotenv_values(project, token, expiry, values)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents a stale or foreign file from being replaced.
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            for key, value in sorted(values.items()):
                if "\n" in value or "\r" in value:
                    raise ValueError("Invalid recovery dotenv value")
                stream.write(f"{key}={value}\n")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def read_recovery_dotenv(path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or key in values:
            raise RuntimeError("Refusing cleanup: invalid recovery dotenv")
        values[key] = value
    return values


def controlled_docker_environment(environment=None, context_name=None, *, endpoint=None):
    source = os.environ if environment is None else environment
    result = {key: str(source[key]) for key in DOCKER_ENV_KEYS if source.get(key)}
    if context_name is not None:
        if not DOCKER_CONTEXT_PATTERN.fullmatch(context_name):
            raise ValueError("Invalid local Docker context name")
        result["DOCKER_CONTEXT"] = context_name
    if endpoint is not None:
        if context_name is not None:
            raise ValueError("Docker context discovery and endpoint binding are exclusive")
        result["DOCKER_HOST"] = normalize_local_docker_endpoint(endpoint)
    return result


def normalize_local_docker_endpoint(endpoint):
    if not isinstance(endpoint, str) or not endpoint or endpoint.strip() != endpoint:
        raise ValueError("Docker endpoint is missing or ambiguous")
    pipe = re.fullmatch(r"npipe:/{2,4}\./pipe/([a-z0-9._-]+)", endpoint.lower())
    if pipe:
        return f"npipe:////./pipe/{pipe[1]}"
    if re.fullmatch(r"unix:///(?:var/run|run/user/[0-9]+)/docker\.sock", endpoint):
        return endpoint
    raise ValueError("Docker context must resolve to an unambiguous local engine endpoint")


def validate_local_docker_context(context_name, environment=None):
    if not isinstance(context_name, str) or not DOCKER_CONTEXT_PATTERN.fullmatch(context_name):
        raise ValueError("Recovery mode requires an explicit Docker context")
    docker_env = controlled_docker_environment(environment, context_name=context_name)
    selected = docker("context", "show", env=docker_env).strip()
    if selected != context_name:
        raise RuntimeError("Docker context selection changed during recovery")
    endpoint = docker("context", "inspect", context_name, "--format",
                      "{{.Endpoints.docker.Host}}", env=docker_env).strip()
    normalized = normalize_local_docker_endpoint(endpoint)
    return context_name, normalized, controlled_docker_environment(docker_env, endpoint=normalized)


def validate_local_campaign_image(image_ref, image_id, environment):
    if (not isinstance(image_ref, str) or not IMAGE_REF_PATTERN.fullmatch(image_ref)
            or not isinstance(image_id, str) or not IMAGE_ID_PATTERN.fullmatch(image_id)):
        raise ValueError("Recovery mode requires an explicit tagged local image and immutable image ID")
    resolved_id = docker("image", "inspect", "--format", "{{.Id}}", image_id,
                         env=environment).strip()
    if resolved_id != image_id:
        raise RuntimeError("Selected campaign image ID is not present locally")
    tagged_id = docker("image", "inspect", "--format", "{{.Id}}", image_ref,
                       env=environment).strip()
    if tagged_id != image_id:
        raise RuntimeError("Selected local campaign image tag does not match its immutable ID")
    return image_id


def recovery_dotenv_values(environment):
    keys = {
        "MJOBS_DEV_GUARD_TOKEN", "MJOBS_DEV_GUARD_EXPIRES",
        "POSTGRES_PASSWORD", "MJOBS_CREDENTIAL_ENCRYPTION_KEY",
        "MJOBS_PORT", "MJOBS_IMAGE",
        "MJOBS_WORKER_LOG_LEVEL", "MJOBS_SUBMISSION_HOURLY_LIMIT",
        "MJOBS_SUBMISSION_DAILY_LIMIT", "MJOBS_SUBMISSION_COMPANY_LIMIT",
        "MJOBS_SOURCE_COLLECTION_CONCURRENCY", "MJOBS_COMPANY_DISCOVERY_CONCURRENCY",
        "MJOBS_AI_CONCURRENCY", "MJOBS_DOCUMENT_GENERATION_CONCURRENCY",
        "MJOBS_APPLICATION_AUTOMATION_CONCURRENCY", "MJOBS_TRANSIENT_RETENTION_CONFIG",
        "MJOBS_TRANSIENT_RETENTION_INTERVAL_SECONDS", "MJOBS_MOCK_SCENARIO",
        "MJOBS_RECOVERY_IMAGE_REF", "MJOBS_RECOVERY_IMAGE_ID",
        "MJOBS_RECOVERY_DOCKER_CONTEXT", "MJOBS_RECOVERY_DOCKER_ENDPOINT",
        *RECOVERY_ENV_VALUES.keys(),
    }
    return {key: str(environment.get(key, "")) for key in keys}


def verify_owned(project, token, recovery_mode=False, env=None):
    if not PATTERN.fullmatch(project) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid disposable project identity")
    rows = containers(project, env=env)
    if not rows and not recovery_mode:
        raise RuntimeError("No labelled containers to establish fixture ownership")
    expected_mode = RECOVERY_MODE if recovery_mode else None
    for row in rows:
        if (row.get(PROJECT_LABEL) != project or row.get(TOKEN_LABEL) != token
                or row.get(SERVICE_LABEL) not in SERVICES
                or row.get(MODE_LABEL) != expected_mode):
            raise RuntimeError("Refusing cleanup: project contains an unowned container")
    expiries = {row.get(EXPIRY_LABEL) for row in rows}
    # Compose-created volumes and networks are scoped to the exact generated
    # project. Refuse additional resources that might belong to another operator.
    if recovery_mode:
        resources = [("volume", row) for row in
                     inspect_resources("volume", project, include_named=True, env=env)]
        resources.extend(("network", row) for row in
                         inspect_resources("network", project, include_named=True, env=env))
        if not rows and not resources:
            # A failed compose up may have created nothing; there is nothing to reap.
            return False
        expected_labels = {
            PROJECT_LABEL: project, TOKEN_LABEL: token,
            MODE_LABEL: RECOVERY_MODE,
        }
        for kind, row in resources:
            labels = row["Labels"]
            expected_names = VOLUMES if kind == "volume" else NETWORKS
            if (row.get("Name") not in {f"{project}_{part}" for part in expected_names}
                    or any(labels.get(key) != value for key, value in expected_labels.items())
                    or not labels.get(EXPIRY_LABEL)):
                raise RuntimeError("Refusing cleanup: recovery resource ownership mismatch")
            expiries.add(labels[EXPIRY_LABEL])
        if not resources and not rows:
            return False
        if (len(expiries) != 1 or not next(iter(expiries))
                or any(row.get(EXPIRY_LABEL) != next(iter(expiries)) for row in rows)
                or any(row["Labels"].get(EXPIRY_LABEL) != next(iter(expiries))
                       for _, row in resources)):
            raise RuntimeError("Refusing cleanup: ambiguous fixture lease")
        return next(iter(expiries))

    if len(expiries) != 1 or not next(iter(expiries)):
        raise RuntimeError("Refusing cleanup: ambiguous fixture lease")
    names = docker("volume", "ls", "-q", "--filter",
                   f"label={PROJECT_LABEL}={project}", env=env).splitlines()
    if any(name not in {f"{project}_{part}" for part in VOLUMES} for name in names):
        raise RuntimeError("Refusing cleanup: unexpected project volume")
    network_ids = docker("network", "ls", "-q", "--filter",
                         f"label={PROJECT_LABEL}={project}", env=env).split()
    if network_ids:
        network_names = docker("network", "inspect", "--format",
                               "{{.Name}}", *network_ids, env=env).splitlines()
        if any(name not in {f"{project}_{part}" for part in NETWORKS}
               for name in network_names):
            raise RuntimeError("Refusing cleanup: unexpected project network")
    return True


def compose_args(project, recovery_mode=False):
    if not PATTERN.fullmatch(project):
        raise ValueError("Not an isolated MJobs fixture project")
    files = compose_files(recovery_mode)
    file_args = tuple(part for path in files for part in ("--file", path))
    env_args = ("--env-file", str(recovery_env_path(project))) if recovery_mode else ()
    return ("compose", *env_args, *file_args, "--project-directory", str(ROOT),
            "--project-name", project, "--profile", "fixture")


DIAGNOSTIC_INSPECT_FORMAT = (
    '{{index .Config.Labels "com.docker.compose.project"}}|'
    '{{index .Config.Labels "com.mjobs.dev.guard"}}|'
    '{{index .Config.Labels "com.mjobs.dev.guard.mode"}}|'
    '{{index .Config.Labels "com.docker.compose.service"}}|'
    '{{index .Config.Labels "com.mjobs.dev.expires"}}|'
    "{{.State.Pid}}|{{.State.Status}}|{{.Image}}|{{.State.ExitCode}}|"
    "{{if .State.Health}}{{.State.Health.Status}}{{end}}|"
    "{{if .State.Health}}{{.State.Health.FailingStreak}}{{end}}|"
    "{{if .State.Health}}{{range .State.Health.Log}}{{.ExitCode}},{{end}}{{end}}"
)


def startup_health_diagnostics(project, token, env, *, recovery_mode=False):
    """Read bounded, allowlisted startup state for this token/lease-owned fixture."""
    def rejected():
        raise RuntimeError("Startup diagnostics rejected unowned or malformed fixture state")

    if (not isinstance(project, str) or not PATTERN.fullmatch(project)
            or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
            or type(env) is not dict or type(recovery_mode) is not bool
            or env.get("COMPOSE_PROJECT_NAME") != project
            or env.get("MJOBS_DEV_GUARD_TOKEN") != token):
        rejected()
    expiry = env.get("MJOBS_DEV_GUARD_EXPIRES")
    if not isinstance(expiry, str) or not re.fullmatch(r"[0-9]{1,12}", expiry):
        rejected()
    if recovery_mode:
        endpoint = env.get("MJOBS_RECOVERY_DOCKER_ENDPOINT")
        try:
            if (env.get("DOCKER_HOST") != endpoint or env.get("DOCKER_CONTEXT")
                    or normalize_local_docker_endpoint(endpoint) != endpoint
                    or env.get("COMPOSE_FILE") != os.pathsep.join(compose_files(True))
                    or env.get("COMPOSE_ENV_FILES") != str(recovery_env_path(project))):
                rejected()
        except (TypeError, ValueError):
            rejected()

    raw_ids = docker("ps", "-aq", "--filter", f"label={PROJECT_LABEL}={project}",
                     env=env, timeout=5)
    if not isinstance(raw_ids, str) or len(raw_ids) > 4096:
        rejected()
    ids = raw_ids.split()
    if (len(ids) > len(SERVICES) or len(set(ids)) != len(ids)
            or any(re.fullmatch(r"[0-9a-f]{12,64}", value) is None for value in ids)):
        rejected()

    def integer(value, maximum):
        if not re.fullmatch(r"0|[1-9][0-9]{0,9}", value):
            rejected()
        number = int(value)
        if number > maximum:
            rejected()
        return number

    diagnostics = []
    seen_services = set()
    for container_id in ids:
        raw = docker("inspect", "--format", DIAGNOSTIC_INSPECT_FORMAT,
                     container_id, env=env, timeout=5)
        if not isinstance(raw, str) or len(raw) > 8192:
            rejected()
        fields = raw.split("|")
        if len(fields) != 12:
            rejected()
        owner_project, owner_token, mode, service, expires = fields[:5]
        expected_mode = RECOVERY_MODE if recovery_mode else ""
        if (owner_project != project or owner_token != token or mode != expected_mode
                or service not in SERVICES or expires != expiry or service in seen_services):
            rejected()
        seen_services.add(service)
        pid_text, state, image_id, exit_text, health, streak_text, exits_text = fields[5:]
        if (state not in {"created", "running", "paused", "restarting", "exited", "dead"}
                or not IMAGE_ID_PATTERN.fullmatch(image_id)
                or health not in {"", "starting", "healthy", "unhealthy"}):
            rejected()
        pid = integer(pid_text, 2**31 - 1)
        exit_code = integer(exit_text, 255)
        if ((state == "running" and pid == 0)
                or (state in {"created", "exited", "dead"} and pid != 0)):
            rejected()
        if (not health and (streak_text or exits_text)) or (health and not streak_text):
            rejected()
        streak = integer(streak_text, 2**31 - 1) if streak_text else None
        exit_values = exits_text.removesuffix(",").split(",") if exits_text else []
        if len(exit_values) > 16:
            rejected()
        health_exits = [integer(value, 255) for value in exit_values]
        affected = (
            state == "running" and health in {"starting", "unhealthy"}
            or state != "running"
            and not (service == "migrate" and state == "exited" and exit_code == 0)
        )
        if affected:
            diagnostics.append({
                "service": service, "state": state, "image_id": image_id,
                "exit_code": exit_code, "health_status": health or None,
                "health_exit_code": health_exits[-1] if health_exits else None,
                "health_failing_streak": streak,
            })
    return sorted(diagnostics, key=lambda row: row["service"])


def emit_startup_health_diagnostics(project, token, env, *, recovery_mode=False):
    try:
        rows = startup_health_diagnostics(project, token, env, recovery_mode=recovery_mode)
        if rows:
            print(json.dumps({"startup_health": rows}, sort_keys=True),
                  file=sys.stderr, flush=True)
    except Exception:
        # Diagnostics never replace the original startup error or scoped cleanup.
        return


def docker_timestamp_epoch(value):
    """Parse a Docker RFC 3339 timestamp (nanosecond precision) to epoch seconds."""
    match = DOCKER_TIMESTAMP_PATTERN.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    try:
        moment = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second),
                          int((fraction or "0")[:6].ljust(6, "0")), tzinfo=timezone.utc)
    except ValueError:
        return None
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        moment -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return moment.timestamp()


def failed_start_resources(project, token, started_at, env=None):
    """Prove the only resources a failed ``compose up`` left for this exact project.

    Allowed only when the project has no containers at all: every volume/network
    must be strictly named for this generated project, carry the Compose project
    and resource labels, have been created by this run, and be unused. Anything
    else (an extra resource, an unlabelled one, a pre-existing one, or one attached
    to a container) refuses the whole cleanup so a human reviews it.
    """
    if not PATTERN.fullmatch(project) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid disposable project identity")
    if not isinstance(started_at, (int, float)) or isinstance(started_at, bool):
        raise ValueError("Failed-start cleanup requires this run's start time")
    if containers(project, env=env):
        raise RuntimeError("Refusing failed-start cleanup: project has containers")
    found = [("volume", row, COMPOSE_VOLUME_LABEL, VOLUMES, "CreatedAt")
             for row in inspect_resources("volume", project, include_named=True, env=env)]
    found.extend(("network", row, COMPOSE_NETWORK_LABEL, NETWORKS, "Created")
                 for row in inspect_resources("network", project, include_named=True, env=env))
    earliest = started_at - FAILED_START_CLOCK_SLACK_SECONDS
    for kind, row, part_label, allowed, created_key in found:
        labels = row["Labels"]
        part = labels.get(part_label)
        if (part not in allowed or row.get("Name") != f"{project}_{part}"
                or labels.get(PROJECT_LABEL) != project
                or labels.get(TOKEN_LABEL, token) != token):
            raise RuntimeError("Refusing failed-start cleanup: resource ownership mismatch")
        created = docker_timestamp_epoch(row.get(created_key))
        if created is None or created < earliest:
            raise RuntimeError("Refusing failed-start cleanup: resource was not created by this run")
        if kind == "network" and row.get("Containers"):
            raise RuntimeError("Refusing failed-start cleanup: network has attached containers")
        if kind == "volume" and docker("ps", "-aq", "--filter",
                                       f"volume={row['Name']}", env=env).split():
            raise RuntimeError("Refusing failed-start cleanup: volume is attached to a container")
    return found


def cleanup_failed_start(project, token, started_at, env=None):
    """Remove only the proven leftovers of a failed Compose start; return count."""
    found = failed_start_resources(project, token, started_at, env=env)
    for kind in ("volume", "network"):
        names = [row["Name"] for item_kind, row, *_ in found if item_kind == kind]
        if names:
            docker(kind, "rm", *names, env=env)
    if any(project_resources(project, env=env).values()):
        raise RuntimeError("Failed-start cleanup not proven: project resources remain")
    return len(found)


def cleanup(project, token, env=None, recovery_mode=False, *, expected_expiry=None,
            failed_start_since=None):
    """Remove a fixture project.

    ``failed_start_since`` (epoch seconds when ``compose up`` began) is supplied only
    by the run that created the project, after ``up`` failed. If no container exists
    it selects the strict failed-start path instead of refusing for lack of ownership.
    """
    if failed_start_since is not None:
        if recovery_mode:
            raise ValueError("Failed-start cleanup is for default-mode fixtures only")
        if not PATTERN.fullmatch(project):
            raise ValueError("Invalid disposable project identity")
        if not containers(project, env=env):
            cleanup_failed_start(project, token, failed_start_since, env=env)
            return
    env_file = None
    if recovery_mode:
        env_file = recovery_env_path(project)
        if env_file.is_symlink() or not env_file.is_file():
            raise RuntimeError("Refusing recovery cleanup: controlled dotenv is missing or unsafe")
        values = read_recovery_dotenv(env_file)
        expiry = values.get("MJOBS_DEV_GUARD_EXPIRES", "")
        if not re.fullmatch(r"[0-9]+", expiry):
            raise RuntimeError("Refusing recovery cleanup: invalid recorded fixture lease")
        validate_recovery_dotenv_values(
            project, token, expiry if expected_expiry is None else expected_expiry, values)
        expected_endpoint = values["MJOBS_RECOVERY_DOCKER_ENDPOINT"]
        if env is not None and env.get("DOCKER_HOST") != expected_endpoint:
            raise RuntimeError("Refusing recovery cleanup: caller engine differs from fixture engine")
        docker_env = controlled_docker_environment(env, endpoint=expected_endpoint)
        owned = verify_owned(project, token, recovery_mode=True, env=docker_env)
        if not owned:
            if env is not None:
                env_file.unlink(missing_ok=True)
            return
    else:
        owned = verify_owned(project, token, recovery_mode=False, env=env)
    # Compose interpolates its config even for "down". Supply non-production,
    # cleanup-only placeholders if the independent watchdog has no parent env.
    # Never read or reuse production secrets when reaping an expired fixture.
    if recovery_mode:
        if owned != expiry:
            raise RuntimeError("Refusing recovery cleanup: observed fixture lease differs from recorded lease")
    else:
        rows = containers(project, env=env)
        expiries = {row.get(EXPIRY_LABEL) for row in rows}
        if len(expiries) != 1 or not next(iter(expiries)):
            raise RuntimeError("Refusing cleanup: ambiguous fixture lease")
        expiry = next(iter(expiries))
    compose_env = dict(os.environ if env is None else env)
    if recovery_mode:
        compose_env = dict(docker_env)
        compose_env.update(values)
        compose_env["COMPOSE_ENV_FILES"] = str(env_file)
    compose_env.update({
        "MJOBS_DEV_GUARD_TOKEN": token,
        "MJOBS_DEV_GUARD_EXPIRES": expiry,
    })
    if env is None and not recovery_mode:
        compose_env["POSTGRES_PASSWORD"] = "fixture-cleanup-only"
        compose_env["MJOBS_CREDENTIAL_ENCRYPTION_KEY"] = "fixture-cleanup-only"
    compose_env.pop("COMPOSE_FILE", None)
    # Only newly generated, token-labelled projects reach this call. Preserve
    # images/build cache; delete the disposable project's own test volumes.
    if recovery_mode:
        compose_env["MJOBS_DEV_GUARD_TOKEN"] = token
        compose_env["MJOBS_DEV_GUARD_EXPIRES"] = expiry
    docker(*compose_args(project, recovery_mode), "down", "--remove-orphans", "--volumes",
           env=compose_env, timeout=180)
    if recovery_mode and env_file is not None:
        env_file.unlink(missing_ok=True)


def inventory(env=None):
    grouped = defaultdict(list)
    for row in containers(env=env):
        project = row.get(PROJECT_LABEL, "")
        if PATTERN.fullmatch(project):
            grouped[project].append(row)
    result = []
    for project, rows in sorted(grouped.items()):
        tokens = {r.get(TOKEN_LABEL) for r in rows}
        expiries = {r.get(EXPIRY_LABEL) for r in rows}
        modes = {r.get(MODE_LABEL) for r in rows}
        if modes == {None}:
            mode = "default"
        elif modes == {RECOVERY_MODE}:
            mode = RECOVERY_MODE
        else:
            mode = "invalid"
        managed = (len(tokens) == 1 and len(expiries) == 1
                   and next(iter(tokens)) is not None
                   and next(iter(expiries)) is not None
                   and mode != "invalid")
        entry = {
            "project": project, "containers": len(rows), "managed": managed,
            "expires": next(iter(expiries)) if managed else None,
            "token": next(iter(tokens)) if managed else None,
        }
        # Preserve the default audit output shape for existing consumers.
        if mode == RECOVERY_MODE:
            entry["mode"] = mode
        result.append(entry)
    return result


def recovery_resource_inventory(env=None):
    resource_grouped = defaultdict(list)
    for kind in ("volume", "network"):
        for resource in inspect_resources(kind, recovery_mode=True, env=env):
            labels = resource["Labels"]
            project = labels.get(PROJECT_LABEL, "")
            if PATTERN.fullmatch(project):
                resource_grouped[project].append((kind, resource))
    result = []
    for project, resources in sorted(resource_grouped.items()):
        tokens = {row["Labels"].get(TOKEN_LABEL) for _, row in resources}
        expiries = {row["Labels"].get(EXPIRY_LABEL) for _, row in resources}
        valid_names = all(
            row.get("Name") in {f"{project}_{part}" for part in
                                 (VOLUMES if kind == "volume" else NETWORKS)}
            and row["Labels"].get(MODE_LABEL) == RECOVERY_MODE
            for kind, row in resources)
        token = next(iter(tokens)) if len(tokens) == 1 else None
        expiry = next(iter(expiries)) if len(expiries) == 1 else None
        managed = (valid_names and len(tokens) == 1 and bool(re.fullmatch(r"[0-9a-f]{32}", token or ""))
                   and len(expiries) == 1 and bool(expiry))
        result.append({
            "project": project, "containers": 0, "resources": len(resources),
            "managed": managed, "expires": expiry if managed else None,
            "token": token if managed else None, "mode": RECOVERY_MODE,
        })
    return result


def sweep(apply=False, recovery_only=False, env=None):
    now = int(time.time())
    rows = inventory(env=env)
    known_projects = {row["project"] for row in rows}
    rows.extend(row for row in recovery_resource_inventory(env=env)
                if row["project"] not in known_projects)
    if recovery_only:
        rows = [row for row in rows if row.get("mode") == RECOVERY_MODE]
    for row in rows:
        if not row["managed"]:
            continue
        try:
            expiry = int(row["expires"])
        except (TypeError, ValueError):
            continue
        if expiry > now:
            continue
        print(f"Expired managed fixture: {row['project']} ({row['containers']} containers)")
        if apply:
            if row.get("mode") == RECOVERY_MODE:
                cleanup(row["project"], row["token"], env=env, recovery_mode=True)
            elif not recovery_only:
                cleanup(row["project"], row["token"])
            print("Removed only token-verified disposable fixture")


def choose_port():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        return server.getsockname()[1]


def fixture_environment(project, token, expiry, port, recovery_mode=False, *,
                       image_ref=None, image_id=None, docker_context=None,
                       docker_endpoint=None, mock_scenario=None):
    if recovery_mode:
        if mock_scenario is not None and mock_scenario not in RECOVERY_MOCK_SCENARIOS:
            raise ValueError("Unsupported recovery mock scenario")
        if (not IMAGE_REF_PATTERN.fullmatch(image_ref or "")
                or not IMAGE_ID_PATTERN.fullmatch(image_id or "")
                or not DOCKER_CONTEXT_PATTERN.fullmatch(docker_context or "")
                or normalize_local_docker_endpoint(docker_endpoint) != docker_endpoint):
            raise ValueError("Recovery mode requires admitted local context and image identities")
        env = controlled_docker_environment(endpoint=docker_endpoint)
    else:
        env = os.environ.copy()
    # Never reuse production credentials for isolated synthetic test data.
    env.update({
        "COMPOSE_PROJECT_NAME": project,
        "COMPOSE_PROFILES": "fixture",
        "MJOBS_PORT": str(port),
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_COMPOSE_MOCK": "1",
        "MJOBS_DEV_GUARD_TOKEN": token,
        "MJOBS_DEV_GUARD_EXPIRES": str(expiry),
        "POSTGRES_PASSWORD": secrets.token_urlsafe(24),
        "MJOBS_CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(
            secrets.token_bytes(32)).decode("ascii"),
    })
    if recovery_mode:
        env.update(RECOVERY_ENV_VALUES)
        env.update(recovery_synthetic_credentials(token))
        env["MJOBS_IMAGE"] = image_id
        env["MJOBS_RECOVERY_IMAGE_REF"] = image_ref
        env["MJOBS_RECOVERY_IMAGE_ID"] = image_id
        env["MJOBS_RECOVERY_DOCKER_CONTEXT"] = docker_context
        env["MJOBS_RECOVERY_DOCKER_ENDPOINT"] = docker_endpoint
        env.setdefault("MJOBS_WORKER_LOG_LEVEL", "WARNING")
        env.setdefault("MJOBS_SUBMISSION_HOURLY_LIMIT", "3")
        env.setdefault("MJOBS_SUBMISSION_DAILY_LIMIT", "10")
        env.setdefault("MJOBS_SUBMISSION_COMPANY_LIMIT", "1")
        env.setdefault("MJOBS_SOURCE_COLLECTION_CONCURRENCY", "2")
        env.setdefault("MJOBS_COMPANY_DISCOVERY_CONCURRENCY", "1")
        env.setdefault("MJOBS_AI_CONCURRENCY", "1")
        env.setdefault("MJOBS_DOCUMENT_GENERATION_CONCURRENCY", "1")
        env.setdefault("MJOBS_APPLICATION_AUTOMATION_CONCURRENCY", "1")
        env.setdefault("MJOBS_TRANSIENT_RETENTION_CONFIG", "")
        env.setdefault("MJOBS_TRANSIENT_RETENTION_INTERVAL_SECONDS", "86400")
        env["MJOBS_MOCK_SCENARIO"] = "baseline" if mock_scenario is None else mock_scenario
    # Explicit -f flags are used; never inherit a caller's other Compose stack.
    env.pop("COMPOSE_FILE", None)
    if recovery_mode:
        env["COMPOSE_FILE"] = os.pathsep.join(compose_files(recovery_mode=True))
        env["COMPOSE_ENV_FILES"] = str(recovery_env_path(project))
    return env


def spawn_watchdog(project, token, expiry, recovery_mode=False, *, postgres=False,
                   container_id=None):
    log_dir = ROOT / "outputs" / "dev-fixture-guard"
    log_dir.mkdir(parents=True, exist_ok=True)
    output = open(log_dir / f"{project}.watchdog.log", "ab")
    kwargs = {"cwd": ROOT, "stdin": subprocess.DEVNULL,
              "stdout": output, "stderr": subprocess.STDOUT}
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS
                                    | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        kwargs["start_new_session"] = True
    command = [sys.executable, "-m", "tools.dev_fixture_guard", "watchdog",
               project, token, str(expiry)]
    if postgres:
        command.extend(["--profile", POSTGRES_PROFILE])
        if container_id is not None:
            command.extend(["--container-id", container_id])
    if recovery_mode:
        command.append("--recovery")
        path = recovery_env_path(project)
        recovery_environment_file(project, token, expiry)
        values = read_recovery_dotenv(path)
        watchdog_env = controlled_docker_environment(
            endpoint=values["MJOBS_RECOVERY_DOCKER_ENDPOINT"])
        watchdog_env["MJOBS_MOCK_SCENARIO"] = values["MJOBS_MOCK_SCENARIO"]
        watchdog_env["COMPOSE_FILE"] = os.pathsep.join(compose_files(recovery_mode=True))
        watchdog_env["COMPOSE_ENV_FILES"] = str(path)
        kwargs["env"] = watchdog_env
    try:
        return subprocess.Popen(
            command, **kwargs)
    finally:
        output.close()


# --- PostgreSQL-only profile -------------------------------------------------
# A single labelled container (no Compose project, no volumes, no networks)
# that exposes an isolated mjobs_test database on a loopback-only random port.
# It shares the guard's ownership token, lease label, watchdog and sweep rules.
POSTGRES_PROFILE = "postgres"
POSTGRES_PROFILE_LABEL = "com.mjobs.dev.guard.profile"
POSTGRES_IMAGE_REF = "postgres:17"
# Digest of the local postgres:17 image resolved on the reviewed workstation.
# Any other local image makes every PostgreSQL fixture refuse to start.
POSTGRES_IMAGE_ID = "sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f"
POSTGRES_DATABASE = "mjobs_test"
POSTGRES_USER = "mjobs"
POSTGRES_DEFAULT_TTL_MINUTES = 60
POSTGRES_MAX_TTL_MINUTES = 240
POSTGRES_MEMORY = "512m"
POSTGRES_CPUS = "1"
POSTGRES_PIDS_LIMIT = "256"
POSTGRES_READY_TIMEOUT_SECONDS = 90
# Documented exit statuses for the PostgreSQL profile (see the runbook).
POSTGRES_EXIT_INTERRUPTED = 130
POSTGRES_EXIT_TIMEOUT = 124
POSTGRES_EXIT_MANUAL_REVIEW = 3
POSTGRES_TARGET_NAMES = frozenset({
    "MJOBS_DATABASE_URL", "MJOBS_DATABASE_URL_FILE", "MJOBS_ACCEPTANCE_HISTORY_DB",
    "DATABASE_URL", "MJOBS_TEST_POSTGRES_URL", "MJOBS_57_DISPOSABLE_POSTGRES_URL",
})


class ManualReviewRequired(RuntimeError):
    """Cleanup could not be proven; an operator must remove the exact container."""


def manual_review_error(project, container_id, reason):
    where = container_id or "unknown (create did not return an ID)"
    return ManualReviewRequired(
        f"MANUAL_REVIEW_REQUIRED: PostgreSQL fixture project={project} "
        f"container_id={where}; cleanup not proven ({reason}). Inspect and remove only "
        f"that exact container ID (label {POSTGRES_PROFILE_LABEL}={POSTGRES_PROFILE}); "
        "do not prune.")


def fail_closed_exit_status(exc):
    return POSTGRES_EXIT_MANUAL_REVIEW if isinstance(exc, ManualReviewRequired) else 1


class RunOutcome(enum.Enum):
    """Typed result of the child phase; used instead of free-form failure strings."""
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    TIMEOUT = "timeout"
    FAILED = "failed"


class PostgresContainerStatus(enum.Enum):
    """Bounded Docker state labels allowed in a synthetic failure receipt."""
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    RESTARTING = "restarting"
    REMOVING = "removing"
    EXITED = "exited"
    DEAD = "dead"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PostgresFailureState:
    status: PostgresContainerStatus
    oom_killed: bool | None = None
    exit_code: int | None = None
    restart_count: int | None = None
    started_at_utc: str | None = None
    finished_at_utc: str | None = None

    def receipt(self):
        """Return only fixed-name, validated values; never raw inspect fields."""
        result = {"status": self.status.value}
        for key in ("oom_killed", "exit_code", "restart_count",
                    "started_at_utc", "finished_at_utc"):
            value = getattr(self, key)
            if value is not None:
                result[key] = value
        return result


def postgres_failure_state(row):
    """Extract bounded inspect metadata from an already ownership-verified row."""
    state = row.get("State") if isinstance(row, dict) else None
    if not isinstance(state, dict):
        state = {}
    status_value = state.get("Status")
    try:
        status = PostgresContainerStatus(status_value)
    except (TypeError, ValueError):
        status = PostgresContainerStatus.UNKNOWN

    def bounded_integer(value, maximum):
        return value if type(value) is int and 0 <= value <= maximum else None

    def utc_timestamp(value):
        try:
            epoch = docker_timestamp_epoch(value)
        except (OverflowError, OSError, ValueError, TypeError):
            return None
        if epoch is None or epoch <= 0:
            return None
        try:
            moment = datetime.fromtimestamp(epoch, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
        return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")

    oom_killed = state.get("OOMKilled")
    restart_count = row.get("RestartCount") if isinstance(row, dict) else None
    return PostgresFailureState(
        status=status,
        oom_killed=oom_killed if type(oom_killed) is bool else None,
        exit_code=bounded_integer(state.get("ExitCode"), 255),
        restart_count=bounded_integer(restart_count, 2**31 - 1),
        started_at_utc=utc_timestamp(state.get("StartedAt")),
        finished_at_utc=utc_timestamp(state.get("FinishedAt")),
    )


def postgres_target_variable(name):
    """Every inherited variable that could select a database or its endpoint."""
    upper = name.upper()
    return (upper.startswith("PG") or upper in POSTGRES_TARGET_NAMES
            or "DATABASE" in upper or "POSTGRES" in upper or "DSN" in upper
            or upper.endswith("_DB"))


def postgres_pinned_image():
    """Return the image that compose.yml pins for the postgres service."""
    text = COMPOSE.read_text(encoding="utf-8")
    match = re.search(r"^  postgres:\n    image: ([^\s]+)$", text, re.MULTILINE)
    if not match:
        raise RuntimeError("Refusing PostgreSQL fixture: compose postgres image pin not found")
    return match.group(1)


def postgres_image_id(env):
    """Resolve the local tag and require the pinned digest; never pull."""
    if postgres_pinned_image() != POSTGRES_IMAGE_REF:
        raise RuntimeError("Refusing PostgreSQL fixture: compose pin differs from guard image")
    try:
        local = docker("image", "inspect", "--format", "{{.Id}}",
                       POSTGRES_IMAGE_REF, env=env).strip()
    except RuntimeError:
        raise RuntimeError("Pinned PostgreSQL image is not present locally; pull it "
                           "manually before running this profile") from None
    if local != POSTGRES_IMAGE_ID:
        raise RuntimeError("Local postgres:17 does not match the pinned PostgreSQL image "
                           "digest; refusing to start")
    return POSTGRES_IMAGE_ID


def postgres_docker_environment(password, source=None):
    """Docker client environment only; the password is never placed in argv."""
    env = dict(os.environ if source is None else source)
    env["POSTGRES_PASSWORD"] = password
    env["PGPASSWORD"] = password
    return env


def postgres_create_arguments(project, token, expiry, image_id):
    return ("create", "--name", project, "--pull", "never", "--restart", "no",
            "--label", f"{TOKEN_LABEL}={token}",
            "--label", f"{EXPIRY_LABEL}={expiry}",
            "--label", f"{POSTGRES_PROFILE_LABEL}={POSTGRES_PROFILE}",
            "--memory", POSTGRES_MEMORY, "--memory-swap", POSTGRES_MEMORY,
            "--cpus", POSTGRES_CPUS, "--pids-limit", POSTGRES_PIDS_LIMIT,
            "--security-opt", "no-new-privileges",
            "--tmpfs", "/var/lib/postgresql/data:rw,size=512m",
            "--tmpfs", "/var/run/postgresql:rw,size=16m",
            "-e", "POSTGRES_PASSWORD",
            "-e", f"POSTGRES_USER={POSTGRES_USER}",
            "-e", f"POSTGRES_DB={POSTGRES_DATABASE}",
            "--publish", "127.0.0.1::5432",
            image_id)


def postgres_inventory(env=None):
    ids = docker("ps", "-aq", "--no-trunc", "--filter",
                 f"label={POSTGRES_PROFILE_LABEL}={POSTGRES_PROFILE}", env=env).split()
    if not ids:
        return []
    lines = docker("inspect", "--format", "{{json .}}", *ids, env=env).splitlines()
    if len(lines) != len(ids):
        raise RuntimeError("PostgreSQL container inspection count mismatch")
    rows = [json.loads(line) for line in lines]
    if any(not isinstance(row, dict) or not isinstance(row.get("Config"), dict)
           or not isinstance(row["Config"].get("Labels"), dict) for row in rows):
        raise RuntimeError("PostgreSQL container labels were unavailable")
    return rows


def postgres_owned_rows(project, token, *, container_id=None, expected_expiry=None, env=None):
    """Token-labelled containers; any mismatch on them fails closed."""
    if not PATTERN.fullmatch(project) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid disposable project identity")
    matched = []
    for row in postgres_inventory(env=env):
        labels = row["Config"]["Labels"]
        if labels.get(TOKEN_LABEL) != token:
            continue
        if (row.get("Name") != f"/{project}"
                or labels.get(POSTGRES_PROFILE_LABEL) != POSTGRES_PROFILE
                or not re.fullmatch(r"[0-9]{1,12}", labels.get(EXPIRY_LABEL) or "")
                or not re.fullmatch(r"[0-9a-f]{64}", row.get("Id") or "")
                or row.get("Image") != POSTGRES_IMAGE_ID
                or (container_id is not None and row.get("Id") != container_id)):
            raise RuntimeError("Refusing cleanup: PostgreSQL fixture ownership mismatch")
        matched.append(row)
    expiries = {row["Config"]["Labels"][EXPIRY_LABEL] for row in matched}
    if len(expiries) > 1 or (expected_expiry is not None and expiries
                             and expiries != {str(expected_expiry)}):
        raise RuntimeError("Refusing cleanup: ambiguous PostgreSQL fixture lease")
    return matched


def cleanup_postgres(project, token, *, container_id=None, expected_expiry=None, env=None,
                     failure_state: list[PostgresFailureState] | None = None):
    """Remove only the verified container (bound to container_id when known)."""
    rows = postgres_owned_rows(project, token, container_id=container_id,
                               expected_expiry=expected_expiry, env=env)
    if not rows:
        return
    if container_id is None and len(rows) != 1:
        raise RuntimeError("Refusing cleanup: ambiguous PostgreSQL fixture containers for token")
    if failure_state is not None:
        # The existing inventory row has passed project, token, lease, image, and ID
        # checks above. Capture only typed State fields before removing that exact ID.
        failure_state.append(postgres_failure_state(rows[0]))
    volume_names = sorted({mount["Name"] for row in rows for mount in row.get("Mounts") or []
                           if mount.get("Type") == "volume" and mount.get("Name")})
    docker("rm", "--force", "--volumes", *[row["Id"] for row in rows], env=env, timeout=120)
    if postgres_owned_rows(project, token, container_id=container_id,
                           expected_expiry=expected_expiry, env=env):
        raise RuntimeError("PostgreSQL fixture container remains after removal")
    if volume_names:
        present = set(docker("volume", "ls", "-q", env=env).split())
        if present & set(volume_names):
            raise RuntimeError("PostgreSQL fixture volume remains after removal")


def sweep_postgres(apply=False, env=None):
    now = int(time.time())
    for row in postgres_inventory(env=env):
        project = str(row.get("Name", "")).lstrip("/")
        labels = row["Config"]["Labels"]
        token = labels.get(TOKEN_LABEL) or ""
        expiry = labels.get(EXPIRY_LABEL) or ""
        if (not PATTERN.fullmatch(project) or not re.fullmatch(r"[0-9a-f]{32}", token)
                or not re.fullmatch(r"[0-9]{1,12}", expiry) or int(expiry) > now):
            continue
        print(f"Expired managed PostgreSQL fixture: {project}")
        if apply:
            try:
                cleanup_postgres(project, token, expected_expiry=expiry, env=env)
            except (RuntimeError, ValueError, OSError) as exc:
                # Every sweep path (CLI, startup and compose) must fail closed with the ID.
                raise manual_review_error(project, row.get("Id"), str(exc)) from None
            print("Removed only token-verified disposable PostgreSQL fixture")


def running_postgres_count(env=None):
    return sum(1 for row in postgres_inventory(env=env)
               if (row.get("State") or {}).get("Status") == "running")


def global_running_fixture_count(env=None):
    """Running fixtures across both profiles (the budget is global)."""
    compose = {row.get(PROJECT_LABEL) for row in containers(running=True, env=env)
               if PATTERN.fullmatch(row.get(PROJECT_LABEL, ""))}
    return len(compose) + running_postgres_count(env=env)


def postgres_host_port(container_id, env):
    lines = docker("port", container_id, "5432/tcp", env=env, timeout=30).splitlines()
    matches = [re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", line.strip()) for line in lines]
    matches = [match for match in matches if match]
    if len(lines) != 1 or len(matches) != 1:
        raise RuntimeError("Loopback PostgreSQL port was not uniquely published")
    port = int(matches[0][1])
    if not 1024 <= port <= 65535:
        raise RuntimeError("Loopback PostgreSQL port is outside the permitted range")
    return port


def wait_postgres_ready(container_id, env, *, timeout=POSTGRES_READY_TIMEOUT_SECONDS):
    """Probe over TCP so the temporary init server cannot pass as ready."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            probe = docker("exec", "-e", "PGPASSWORD", container_id, "psql",
                           "--host", "127.0.0.1", "--username", POSTGRES_USER,
                           "--dbname", POSTGRES_DATABASE, "--tuples-only", "--no-align",
                           "--command", "SELECT 1", env=env, timeout=15)
            if probe == "1":
                return
        except RuntimeError:
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError("Disposable PostgreSQL did not become ready in time")
        time.sleep(1)


def postgres_child_environment(source, dsn):
    """Child sees only the generated DSN; every inherited database target is removed."""
    env = {key: value for key, value in source.items() if not postgres_target_variable(key)}
    env["MJOBS_TEST_POSTGRES_URL"] = dsn
    env["MJOBS_57_DISPOSABLE_POSTGRES_URL"] = dsn
    env["MJOBS_FIXTURE_PROFILE"] = POSTGRES_PROFILE
    return env


def normalized_child_status(code):
    # A negative return code is a signal; report it as a non-zero shell status.
    return code if code >= 0 else 128 - code


def run_postgres(args, command):
    if (args.build or args.recovery or args.exact_image or args.port is not None
            or any(getattr(args, name, None) is not None for name in (
                "image_ref", "image_id", "docker_context", "mock_scenario",
                "docker_endpoint", "postgres_image_id", "redis_image_id"))):
        raise ValueError("PostgreSQL profile accepts only --ttl-minutes, --max-fixtures and a command")
    if not 1 <= args.ttl_minutes <= POSTGRES_MAX_TTL_MINUTES:
        raise ValueError(f"PostgreSQL profile TTL must be 1-{POSTGRES_MAX_TTL_MINUTES} minutes")
    password = secrets.token_urlsafe(24)
    docker_env = postgres_docker_environment(password)
    image_id = postgres_image_id(docker_env)
    sweep_postgres(apply=True, env=docker_env)
    if global_running_fixture_count(env=docker_env) >= args.max_fixtures:
        raise RuntimeError(f"Fixture limit reached (running fixtures across profiles, "
                           f"limit {args.max_fixtures}); inspect audit before starting another")
    project = f"mjobs-fixture-{secrets.token_hex(6)}"
    token = secrets.token_hex(16)
    expiry = int(time.time()) + args.ttl_minutes * 60
    container_id = None
    watchdog = None
    cleaned = False
    cleanup_reason = "no container identity was established"
    code = None
    outcome = RunOutcome.COMPLETED
    failure = ""
    failure_state: list[PostgresFailureState] | None = None
    try:
        container_id = docker(*postgres_create_arguments(project, token, expiry, image_id),
                              env=docker_env, timeout=120).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise RuntimeError("Docker returned an unexpected PostgreSQL container identity")
        watchdog = spawn_watchdog(project, token, expiry, postgres=True,
                                  container_id=container_id)
        docker("start", container_id, env=docker_env, timeout=120)
        wait_postgres_ready(container_id, docker_env)
        port = postgres_host_port(container_id, docker_env)
        dsn = (f"postgresql+psycopg://{POSTGRES_USER}:{password}"
               f"@127.0.0.1:{port}/{POSTGRES_DATABASE}")
        child_env = postgres_child_environment(os.environ, dsn)
        print(f"Starting disposable PostgreSQL {project} container={container_id} "
              f"image={image_id} on 127.0.0.1:{port}", flush=True)
        result = subprocess.run(command, cwd=ROOT, env=child_env,
                                timeout=args.ttl_minutes * 60, check=False)
        code = normalized_child_status(result.returncode)
    except KeyboardInterrupt:
        outcome = RunOutcome.INTERRUPTED
    except subprocess.TimeoutExpired:
        outcome = RunOutcome.TIMEOUT
    except (RuntimeError, ValueError) as exc:
        outcome, failure = RunOutcome.FAILED, str(exc)
    except BaseException as exc:
        outcome, failure = RunOutcome.FAILED, exc.__class__.__name__
    finally:
        if outcome is not RunOutcome.COMPLETED or code not in (None, 0):
            failure_state = []
        try:
            cleanup_postgres(project, token, container_id=container_id,
                             expected_expiry=expiry, env=docker_env,
                             failure_state=failure_state)
            cleaned = True
            print(f"Disposed PostgreSQL fixture {project}", flush=True)
        except (RuntimeError, ValueError, OSError) as exc:
            cleanup_reason = str(exc)
        if failure_state:
            try:
                print("PostgreSQL fixture failure state " +
                      json.dumps(failure_state[0].receipt(), sort_keys=True,
                                 separators=(",", ":")), flush=True)
            except (OSError, ValueError):
                # A bounded diagnostic must not replace the child or cleanup result.
                pass
        if cleaned and watchdog is not None and watchdog.poll() is None:
            watchdog.terminate()
    if not cleaned:
        raise manual_review_error(project, container_id, cleanup_reason)
    if outcome is RunOutcome.INTERRUPTED:
        print("Interrupted; disposable PostgreSQL fixture removal verified", file=sys.stderr,
              flush=True)
        return POSTGRES_EXIT_INTERRUPTED
    if outcome is RunOutcome.TIMEOUT:
        print(f"Child exceeded the {args.ttl_minutes}-minute TTL; disposable PostgreSQL "
              "fixture removal verified", file=sys.stderr, flush=True)
        return POSTGRES_EXIT_TIMEOUT
    if outcome is RunOutcome.FAILED:
        raise RuntimeError(f"PostgreSQL fixture run failed after verified cleanup: {failure}")
    return code


def run(args):
    if getattr(args, "exact_image", False) or any(
            getattr(args, name, None) is not None for name in
            ("docker_endpoint", "postgres_image_id", "redis_image_id")):
        raise ValueError(
            "Exact-image fixture admission is disabled pending verified runtime isolation, "
            "lease handling and approved image provenance"
        )
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise ValueError("Supply a verification command after --")
    if getattr(args, "profile", "compose") == POSTGRES_PROFILE:
        return run_postgres(args, command)
    recovery_mode = bool(getattr(args, "recovery", False))
    image_ref = getattr(args, "image_ref", None)
    image_id = getattr(args, "image_id", None)
    docker_context = getattr(args, "docker_context", None)
    mock_scenario = getattr(args, "mock_scenario", None)
    expected_endpoint = None
    recovery_docker_env = None
    if recovery_mode:
        if args.build:
            raise ValueError("Recovery mode requires a prebuilt image and forbids --build")
        if mock_scenario is not None and mock_scenario not in RECOVERY_MOCK_SCENARIOS:
            raise ValueError("Unsupported recovery mock scenario")
        if image_ref is None or image_id is None or docker_context is None:
            raise ValueError("Recovery mode requires --image-ref, --image-id and --docker-context")
        _, expected_endpoint, recovery_docker_env = validate_local_docker_context(docker_context)
        validate_local_campaign_image(image_ref, image_id, recovery_docker_env)
    else:
        if any(value is not None for value in (image_ref, image_id, docker_context, mock_scenario)):
            raise ValueError("Image, Docker context and mock scenario selection are recovery-only options")
        # Expired fixtures owned by this utility are safely reaped on the next run.
        sweep(apply=True)
        sweep_postgres(apply=True)
    running = containers(running=True, env=recovery_docker_env)
    existing = {row.get(PROJECT_LABEL) for row in running
                if PATTERN.fullmatch(row.get(PROJECT_LABEL, ""))}
    # The budget is global across profiles, so running PostgreSQL fixtures count too.
    existing_total = len(existing) + running_postgres_count(env=recovery_docker_env)
    if existing_total >= args.max_fixtures:
        raise RuntimeError(
            f"Fixture limit reached ({len(existing)} running, "
            f"limit {args.max_fixtures}); inspect audit before starting another")
    project = f"mjobs-fixture-{secrets.token_hex(6)}"
    if any(project_resources(project, env=recovery_docker_env).values()):
        raise RuntimeError("Generated fixture identity collides with existing resources")
    token = secrets.token_hex(16)
    expiry = int(time.time()) + args.ttl_minutes * 60
    port = args.port or choose_port()
    env = fixture_environment(project, token, expiry, port, recovery_mode=recovery_mode,
                              image_ref=image_ref, image_id=image_id,
                              docker_context=docker_context,
                              docker_endpoint=expected_endpoint, mock_scenario=mock_scenario)
    if recovery_mode:
        recovery_environment_file(project, token, expiry, environment=env)
    try:
        watchdog = spawn_watchdog(project, token, expiry, recovery_mode=recovery_mode)
    except Exception:
        if recovery_mode:
            cleanup(project, token, env=env, recovery_mode=True)
        raise
    cleaned = False
    up_started_at = None
    try:
        print(f"Starting disposable {project} on 127.0.0.1:{port}", flush=True)
        build_flag = "--build" if args.build and not recovery_mode else "--no-build"
        if recovery_mode:
            validate_local_campaign_image(image_ref, image_id, env)
        up_started_at = time.time()
        try:
            docker(*compose_args(project, recovery_mode), "up", "--detach", "--wait",
                   "--wait-timeout", "180", build_flag, env=env, timeout=600)
            up_started_at = None
        except RuntimeError:
            try:
                emit_startup_health_diagnostics(project, token, env, recovery_mode=recovery_mode)
            except Exception:
                pass  # Preserve startup failure and scoped cleanup even if diagnostics fail.
            raise
        # Keep the bounded verification command attached. This process's exit
        # status is preserved, including a timeout or interrupted session.
        result = subprocess.run(command, cwd=ROOT, env=env,
                                timeout=args.ttl_minutes * 60, check=False)
        return result.returncode
    finally:
        try:
            extra = {} if recovery_mode else {"failed_start_since": up_started_at}
            cleanup(project, token, env=env, recovery_mode=recovery_mode, **extra)
            cleaned = True
            print(f"Disposed fixture {project}", flush=True)
        except (RuntimeError, ValueError) as exc:
            print(f"Cleanup not proven; watchdog/sweep can retry: {exc}",
                  file=sys.stderr, flush=True)
        if cleaned and watchdog.poll() is None:
            watchdog.terminate()


def watchdog(project, token, expiry, recovery_mode=False, profile=None, container_id=None):
    seconds = int(expiry) - int(time.time())
    if seconds > 0:
        time.sleep(seconds)
    if profile == POSTGRES_PROFILE:
        # Never swallow a failure here: a silent zero would hide a live container.
        try:
            cleanup_postgres(project, token, container_id=container_id, expected_expiry=expiry)
        except (RuntimeError, ValueError, OSError) as exc:
            raise manual_review_error(project, container_id, str(exc)) from None
        return
    try:
        if recovery_mode:
            cleanup(project, token, env=os.environ, recovery_mode=True, expected_expiry=expiry)
        else:
            cleanup(project, token)
    except (RuntimeError, ValueError) as exc:
        # Normal foreground completion has already removed the project.
        print(f"Watchdog cleanup skipped: {exc}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("audit", help="Read-only inventory of fixture projects")
    s = subs.add_parser("sweep", help="Show/remove expired, tool-owned projects only")
    s.add_argument("--apply", action="store_true")
    r = subs.add_parser("run", help="Run a bounded disposable Docker fixture")
    r.add_argument("--ttl-minutes", type=int, default=POSTGRES_DEFAULT_TTL_MINUTES,
                   help="Lease in minutes (default 60; hard maximum 240)")
    r.add_argument("--max-fixtures", type=int, default=1)
    r.add_argument("--port", type=int)
    r.add_argument("--build", action="store_true")
    r.add_argument("--profile", choices=("compose", POSTGRES_PROFILE), default="compose",
                   help="compose: full 11-service stack; postgres: one loopback PostgreSQL "
                        "mjobs_test container exporting MJOBS_TEST_POSTGRES_URL")
    r.add_argument("--recovery", action="store_true",
                   help="Use the separately bounded restart-count recovery overlay")
    r.add_argument("--exact-image", action="store_true",
                   help="Reserved; exact-image fixture admission is disabled")
    r.add_argument("--docker-endpoint", help=argparse.SUPPRESS)
    r.add_argument("--postgres-image-id", help=argparse.SUPPRESS)
    r.add_argument("--redis-image-id", help=argparse.SUPPRESS)
    r.add_argument("--image-ref", help="Recovery-only local tagged campaign image to admit")
    r.add_argument("--mock-scenario", choices=RECOVERY_MOCK_SCENARIOS,
                   help="Recovery-only synthetic mock ATS scenario (default: baseline)")
    r.add_argument("--image-id", help="Recovery-only immutable sha256 image ID from the build receipt")
    r.add_argument("--docker-context", help="Recovery-only local Docker context to bind")
    r.add_argument("command", nargs=argparse.REMAINDER)
    w = subs.add_parser("watchdog", help=argparse.SUPPRESS)
    w.add_argument("project")
    w.add_argument("token")
    w.add_argument("expiry", type=int)
    w.add_argument("--recovery", action="store_true")
    w.add_argument("--profile", choices=(POSTGRES_PROFILE,))
    w.add_argument("--container-id")
    args = parser.parse_args(argv)
    if args.action == "audit":
        for entry in inventory():
            print(json.dumps({k: v for k, v in entry.items() if k != "token"}))
        for row in postgres_inventory():
            print(json.dumps({"project": row.get("Name", "").lstrip("/"),
                              "profile": POSTGRES_PROFILE,
                              "state": (row.get("State") or {}).get("Status")}))
        return 0
    if args.action == "sweep":
        sweep(apply=args.apply)
        sweep_postgres(apply=args.apply)
        return 0
    if args.action == "watchdog":
        extra = {}
        if args.profile:
            extra["profile"] = args.profile
        if args.container_id:
            extra["container_id"] = args.container_id
        watchdog(args.project, args.token, args.expiry, recovery_mode=args.recovery, **extra)
        return 0
    if not 1 <= args.ttl_minutes <= 240:
        parser.error("TTL must be 1-240 minutes")
    if not 1 <= args.max_fixtures <= 3:
        parser.error("Fixture limit must be 1-3")
    if args.port is not None and not 1024 <= args.port <= 65535:
        parser.error("Port must be 1024-65535")
    return run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ManualReviewRequired as exc:
        print(str(exc), file=sys.stderr, flush=True)
        sys.exit(fail_closed_exit_status(exc))
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"Fixture guard: {exc}", file=sys.stderr)
        sys.exit(1)
