"""Opt-in, non-admin desktop watchdog for a local MJobs Compose project (MJ-REF-027).

Runs in the user session only when the user starts it. Each cycle probes the loopback API
``/health`` (liveness) and ``/ready`` (readiness, including worker and scheduler heartbeats), not
merely process existence. When a check fails it may restart ONLY allow-listed MJobs application
services of the one named Compose project (``docker compose -p <project> restart <service>``),
with exponential backoff and a hard retry cap. Stateful services (postgres, redis, migrate) and
anything outside the project are never restarted. A PostgreSQL or Redis outage (including the HTTP 500
from ``/health``'s database check, and the all-workers-missing readings Redis loss causes) is reported
as ``dependency_outage`` and triggers no restart; configuration/schema faults are reported alongside any
genuinely missing worker. Probes bypass system proxies and never follow redirects. No process is ever killed by PID or name, no
elevation is requested, nothing is submitted, and Compose restart policies are left untouched.

A single supervisor per state directory is enforced with an OS file lock (released by the OS if
the supervisor crashes). State and the last restart reason are stored as fixed, secret-free
codes in ``watchdog-state.json`` inside a private per-user directory.

Usage: ``python -m tools.maintenance.desktop_watchdog run|once|status [--project mjobs --port 18700]``
Stop with Ctrl+C; stopping leaves the stack and ``Set-MJobsUserStartup.ps1`` behaviour intact.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

PROJECT_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
STATE_FILE = "watchdog-state.json"
LOCK_FILE = "watchdog.lock"
STATE_VERSION = 1

# Only these application services may ever be restarted. postgres/redis/migrate/mock are excluded.
OWNED_SERVICES = frozenset(
    {"api", "worker", "scheduler", "source-worker", "company-discovery-worker", "ai-worker", "document-worker"}
)
QUEUE_SERVICE = {
    "mjobs-application": "worker",
    "mjobs-discovery": "source-worker",
    "mjobs-company-discovery": "company-discovery-worker",
    "mjobs-ai": "ai-worker",
    "mjobs-document": "document-worker",
}
# Readiness faults a service restart cannot fix or must not touch: reported only.
REPORT_ONLY_CHECKS = ("configuration", "database", "schema", "queue", "mock")
# Outages that make worker/scheduler readings meaningless (heartbeats are read through Redis/PostgreSQL).
OUTAGE_CHECKS = ("database", "queue")

BASE_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 600.0
MAX_CONSECUTIVE_RESTARTS = 5
DEFAULT_INTERVAL_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 5.0


class WatchdogError(RuntimeError):
    pass


class AlreadyRunning(WatchdogError):
    pass


@dataclass(frozen=True)
class Probe:
    """Result of one HTTP probe. ``status`` is None when the endpoint was unreachable."""

    status: int | None
    body: dict | None = None


Prober = Callable[[str], Probe]
Runner = Callable[[str, str], bool]  # (project, service) -> success


@dataclass(frozen=True)
class Verdict:
    healthy: bool
    reason: str  # fixed code, never raw response text
    targets: tuple[str, ...] = ()  # owned services eligible for restart
    report_only: tuple[str, ...] = ()


def validate_loopback_base(base_url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(base_url)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise WatchdogError("The watchdog only probes the loopback MJobs API over http.")
    if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise WatchdogError("The watchdog base URL must be a bare loopback origin.")
    return base_url.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # 3xx surfaces as an HTTPError and is a non-success probe; never followed


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def http_prober(url: str) -> Probe:
    """Loopback-only probe: system proxies are disabled and redirects are never followed."""
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with _OPENER.open(request, timeout=PROBE_TIMEOUT_SECONDS) as response:  # noqa: S310 loopback only
            status, raw = response.status, response.read(65536)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(65536)
    except (OSError, ValueError):
        return Probe(None)
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    return Probe(status, body if isinstance(body, dict) else None)


def compose_runner(project: str, service: str) -> bool:
    if not PROJECT_PATTERN.match(project) or service not in OWNED_SERVICES:
        raise WatchdogError("Refusing to restart a service outside the owned MJobs set.")
    try:
        completed = subprocess.run(  # noqa: S603 fixed argv, no shell
            ["docker", "compose", "-p", project, "restart", service],
            capture_output=True, timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def evaluate(base_url: str, prober: Prober) -> Verdict:
    """Classify the stack. Dependency outages are reported, never "fixed" by restarting app services.

    ``/health`` runs a database SELECT, so a PostgreSQL outage surfaces there as HTTP 500; any answer from
    ``/health`` that is not 200 is therefore re-classified through ``/ready`` before anything is restarted.
    When Redis (queue) is down, ``/ready`` reports every worker and the scheduler as missing because their
    heartbeats live in Redis; those readings are untrustworthy, so nothing is restarted for them.
    """
    health = prober(base_url + "/health")
    if health.status is None:
        return Verdict(False, "health_unreachable", ("api",))
    ready = prober(base_url + "/ready")
    if health.status == 200 and ready.status == 200 and (ready.body or {}).get("status") == "ready":
        return Verdict(True, "ok")
    if ready.status is None:
        return Verdict(False, "ready_unreachable", ("api",))
    checks = (ready.body or {}).get("checks")
    if ready.status != 503 or not isinstance(checks, dict):
        reason = "health_failed" if health.status != 200 else "ready_unexpected"
        return Verdict(False, reason, ("api",))
    report = tuple(name for name in REPORT_ONLY_CHECKS if name in checks and checks[name] is not True)
    if any(name in report for name in OUTAGE_CHECKS):
        # PostgreSQL or Redis is down: worker/scheduler readings are consequences, not independent faults.
        return Verdict(False, "dependency_outage", (), report)
    targets: list[str] = []
    workers = checks.get("workers")
    if isinstance(workers, dict):
        for queue, ok in sorted(workers.items()):
            service = QUEUE_SERVICE.get(queue)
            if ok is not True and service:
                targets.append(service)
    if checks.get("scheduler") is False:
        targets.append("scheduler")
    targets = [t for t in dict.fromkeys(targets) if t in OWNED_SERVICES]
    if targets:
        return Verdict(False, "worker_or_scheduler_not_ready", tuple(targets), report)
    return Verdict(False, "dependency_not_ready" if report else "ready_degraded", (), report)


def backoff_seconds(consecutive_restarts: int) -> float:
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** max(0, consecutive_restarts - 1)))


def default_state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / (".local/state" if os.name != "nt" else "AppData/Local")
    return root / "MJobs" / "watchdog"


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o700)
    return path


class SingleInstanceLock:
    """Non-blocking exclusive OS file lock; the OS releases it if the process dies."""

    def __init__(self, directory: Path):
        self.path = _private_dir(directory) / LOCK_FILE
        self._handle = None

    def acquire(self) -> None:
        handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            handle.close()
            raise AlreadyRunning("Another MJobs watchdog already holds this state directory.") from error
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def read_state(directory: Path) -> dict:
    try:
        data = json.loads((directory / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("version") == STATE_VERSION else {}


def write_state(directory: Path, state: dict) -> None:
    _private_dir(directory)
    temporary = directory / (STATE_FILE + ".tmp")
    temporary.write_text(json.dumps({"version": STATE_VERSION, **state}, sort_keys=True), encoding="utf-8")
    os.replace(temporary, directory / STATE_FILE)


def _num(value, kind):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0:
        return kind(0)
    return kind(value)


def _names(value) -> list:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v in OWNED_SERVICES]


@dataclass
class Watchdog:
    project: str
    base_url: str
    state_dir: Path
    prober: Prober = http_prober
    runner: Runner = compose_runner
    clock: Callable[[], float] = time.time
    max_restarts: int = MAX_CONSECUTIVE_RESTARTS
    _memory: dict = field(default_factory=dict)

    def __post_init__(self):
        if not PROJECT_PATTERN.match(self.project):
            raise WatchdogError("Invalid Compose project name.")
        self.base_url = validate_loopback_base(self.base_url)
        previous = read_state(self.state_dir)
        # Restart counters survive a supervisor crash/restart so the cap cannot be reset by relaunching.
        # Hand-edited or corrupt state must never crash startup: bad field types fall back to safe defaults.
        self._memory = {
            "consecutive_restarts": _num(previous.get("consecutive_restarts"), int),
            "next_restart_not_before": _num(previous.get("next_restart_not_before"), float),
            "last_restart_reason": previous.get("last_restart_reason") if isinstance(previous.get("last_restart_reason"), str) else None,
            "last_restart_services": _names(previous.get("last_restart_services")),
            "last_restart_failed_services": _names(previous.get("last_restart_failed_services")),
            "last_restart_at": _num(previous.get("last_restart_at"), float) or None,
            "total_restarts": _num(previous.get("total_restarts"), int),
        }

    def check_once(self) -> dict:
        now = self.clock()
        verdict = evaluate(self.base_url, self.prober)
        memory = self._memory
        action = "none"
        if verdict.healthy:
            memory["consecutive_restarts"] = 0
            memory["next_restart_not_before"] = 0.0
            status = "healthy"
        elif not verdict.targets:
            status, action = "attention_needed", "report_only"
        elif memory["consecutive_restarts"] >= self.max_restarts:
            status, action = "gave_up", "retry_cap_reached"
        elif now < memory["next_restart_not_before"]:
            status, action = "backing_off", "waiting"
        else:
            succeeded, failed = [], []
            for service in verdict.targets:
                (succeeded if self.runner(self.project, service) else failed).append(service)
            memory["consecutive_restarts"] += 1
            memory["total_restarts"] += 1
            memory["next_restart_not_before"] = now + backoff_seconds(memory["consecutive_restarts"])
            memory["last_restart_reason"] = verdict.reason
            memory["last_restart_services"] = succeeded
            memory["last_restart_failed_services"] = failed
            memory["last_restart_at"] = now
            status = "restart_failed" if not succeeded else "partially_restarted" if failed else "restarted"
            action = "restart"
        snapshot = {
            "status": status,
            "action": action,
            "project": self.project,
            "reason": verdict.reason,
            "report_only_checks": list(verdict.report_only),
            "checked_at": now,
            **memory,
        }
        write_state(self.state_dir, snapshot)
        return snapshot

    def run(self, interval: float, *, max_cycles: int | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
        snapshot: dict = {}
        cycles = 0
        with SingleInstanceLock(self.state_dir):
            while max_cycles is None or cycles < max_cycles:
                snapshot = self.check_once()
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                sleep(interval)
        return snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("run", "once", "status"))
    parser.add_argument("--project", default="mjobs")
    parser.add_argument("--port", type=int, default=18700)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    parser.add_argument("--state-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    state_dir = args.state_dir or default_state_dir()
    if args.command == "status":
        state = read_state(state_dir)
        print(json.dumps(state or {"status": "not_running_or_no_state"}, sort_keys=True, indent=2))
        return 0
    if not 1024 <= args.port <= 65535 or args.interval < 5:
        print("Port must be 1024-65535 and interval at least 5 seconds.", file=sys.stderr)
        return 2
    try:
        dog = Watchdog(args.project, f"http://127.0.0.1:{args.port}", state_dir)
        if args.command == "once":
            with SingleInstanceLock(state_dir):
                snapshot = dog.check_once()
        else:
            snapshot = dog.run(args.interval)
    except AlreadyRunning as error:
        print(str(error), file=sys.stderr)
        return 3
    except WatchdogError as error:
        print(str(error), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    print(json.dumps(snapshot, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
