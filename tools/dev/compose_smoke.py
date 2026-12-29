"""One-command local disposable Compose mock end-to-end smoke runner.

Runs the same ``python -m cli.mock_e2e`` entrypoint that hosted
``connected-acceptance.yml`` invokes against a fresh, guard-labelled Compose
project. It never reuses or targets the live ``mjobs-micro`` project, its
containers, its image tag, or its published port.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time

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
    started_at = time.monotonic()

    docker_preflight()
    token = secrets.token_hex(16)
    expiry = int(time.time()) + ttl_minutes * 60
    env = guard.fixture_environment(project, token, expiry, port)
    env.pop("COMPOSE_ENV_FILES", None)
    # Never build or retag the live mjobs-micro image tag.
    env["MJOBS_IMAGE"] = DISPOSABLE_IMAGE
    env["MJOBS_MOCK_SCENARIO"] = "ordinary-only"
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
        command = build_e2e_command(port, evidence)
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
