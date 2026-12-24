"""Run MJobs CI workflow jobs locally.

Stage 1 of H:/DEV/MJobs-campaign/handoffs/local-ci-staged-plan-20261223.md:
one command per job. Linux jobs run through ``act`` against the real workflow
files and the existing runner image. When ``act`` cannot reproduce a job (for
example matrix ``strategy.job-total`` is empty in act 0.2.99, or a job needs
its own Docker daemon), the wrapper runs that workflow job's own steps inside
the runner image directly.

Safety boundaries:

* The host Docker socket is never passed into a job container
  (``--container-daemon-socket -`` for act, no socket bind for direct runs).
* Docker-backed jobs get a private disposable Docker-in-Docker daemon, never
  the host daemon.
* Service and Docker containers carry one-run ownership labels, a one-hour
  lease and a detached watchdog; cleanup verifies exact IDs before removal.
* One heavy job at a time (OS file lock).
* Refuses heavy jobs when all five Zoomies runner containers are busy.
* Never supplies secrets or a GitHub token to a job.

Usage:
    python -m tools.dev.local_ci --list
    python -m tools.dev.local_ci <job> [options]
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import datetime as _dt
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as _ET
import zipfile

try:
    import yaml
except ImportError:  # pragma: no cover - reported cleanly at runtime
    yaml = None


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IMAGE = "mtl-local-runner:ubuntu-2404-5"
DIND_IMAGE = "mtl-local-dind:27-1"
GITHUB_REPOSITORY = "M-TechLabs/MJobs"
RUNNER_USER = "1001:1001"
LEASE_SECONDS = 60 * 60
LOCK_DIR_NAME = "mjobs-local-ci"
WINDOWS_SAFE_ENV_KEYS = (
    "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "OS",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
)
SENSITIVE_STAGE_NAMES = {".secrets", ".vars", ".input"}


class LocalCiError(RuntimeError):
    """Expected user-facing failure (bad input, safety refusal, missing tool)."""


@dataclass(frozen=True)
class JobSpec:
    name: str
    workflow: str
    job_id: str
    engine: str  # act | direct | windows | direct-dind
    heavy: bool = True
    description: str = ""
    aliases: tuple[str, ...] = ()
    supports_shard: bool = False
    shard_count: int = 0
    limitations: str = ""
    build_only: bool = False


JOBS: dict[str, JobSpec] = {
    "fleet": JobSpec(
        name="fleet",
        workflow="fleet-control.yml",
        job_id="regression",
        engine="windows",
        heavy=False,
        description="Fleet / Windows control regressions (trusted code, host Windows)",
        aliases=("windows",),
        limitations=(
            "Runs the workflow's PowerShell and Node steps on Windows without a VM; "
            "the hosted job uses windows-latest with Node 24."
        ),
    ),
    "python": JobSpec(
        name="python",
        workflow="ci.yml",
        job_id="python",
        engine="act",
        description="Python / unit and integrity",
    ),
    "web": JobSpec(
        name="web",
        workflow="ci.yml",
        job_id="web",
        engine="act",
        description="Web / Vitest and production build",
    ),
    "scoring": JobSpec(
        name="scoring",
        workflow="scoring-acceptance.yml",
        job_id="scoring-browser",
        engine="direct",
        description="Scoring / browser acceptance",
        limitations=(
            "Direct engine: the workflow checks out with an explicit ref expression; "
            "act would fetch that unpushed commit from GitHub instead of using the local "
            "worktree, so the job's steps run in the runner image directly."
        ),
    ),
    "ai-settings": JobSpec(
        name="ai-settings",
        workflow="ai-task-settings-acceptance.yml",
        job_id="settings",
        engine="direct",
        description="Seven independent task settings / API + Chromium",
        limitations=(
            "Direct engine: the workflow checks out with an explicit ref expression; "
            "act would fetch that unpushed commit from GitHub instead of using the local "
            "worktree, so the job's steps run in the runner image directly."
        ),
    ),
    "browser": JobSpec(
        name="browser",
        workflow="browser-regression.yml",
        job_id="browser",
        engine="act",
        description="Browser regression shard (default shard 0 of 4)",
        supports_shard=True,
        shard_count=4,
    ),
    "policy": JobSpec(
        name="policy",
        workflow="ci.yml",
        job_id="repository",
        engine="act",
        heavy=False,
        description="Repository / policy and docs static build",
        aliases=("repository",),
    ),
    "scope": JobSpec(
        name="scope",
        workflow="ci.yml",
        job_id="changes",
        engine="act",
        heavy=False,
        description="Scope / heavy jobs needed",
    ),
    "secret-scan": JobSpec(
        name="secret-scan",
        workflow="secret-scan.yml",
        job_id="scan",
        engine="act",
        heavy=False,
        description="Security / secret scan",
    ),
    "docs": JobSpec(
        name="docs",
        workflow="pages.yml",
        job_id="build",
        engine="direct",
        heavy=False,
        description="Documentation site static build (deploy is not reproducible)",
    ),
    "integration": JobSpec(
        name="integration",
        workflow="integration.yml",
        job_id="shard",
        engine="direct-dind",
        description="Integration / shard N (default 0 of 8) with a private Docker daemon and PostgreSQL/Redis",
        supports_shard=True,
        shard_count=8,
        limitations=(
            "Direct engine because act 0.2.99 leaves strategy.job-total empty for a selected "
            "matrix value; the workflow's SHARD_COUNT would be blank. The job runs with its own "
            "temporary privileged mtl-local-dind:27-1 daemon (never the host socket); PostgreSQL "
            "and Redis run inside that daemon with loopback-only ports, bounds and one-run labels."
        ),
    ),
    "compose": JobSpec(
        name="compose",
        workflow="connected-acceptance.yml",
        job_id="full-stack",
        engine="direct-dind",
        description="Disposable Compose / mock end-to-end (own Docker daemon)",
        limitations=(
            "Runs in the runner image with a private privileged Docker-in-Docker daemon; "
            "the host Docker socket is never mounted."
        ),
    ),
    "devcontainer": JobSpec(
        name="devcontainer",
        workflow="codespaces.yml",
        job_id="devcontainer-smoke",
        engine="direct-dind",
        description="Codespaces devcontainer smoke (own Docker daemon)",
        limitations=(
            "The devcontainers/ci action is replaced by running the same runCmd inside the "
            "runner image with a private Docker-in-Docker daemon; Dockerfile/feature build "
            "fidelity is not identical to the hosted action."
        ),
    ),
    "deployment": JobSpec(
        name="deployment",
        workflow="mjobs-deployment-candidate.yml",
        job_id="candidate",
        engine="direct-dind",
        build_only=True,
        description="Deployment / candidate image build only (never publishes)",
        limitations=(
            "The online exact-SHA check wait is skipped because no GitHub token is supplied; "
            "builds the image locally and never publishes."
        ),
    ),
    "release": JobSpec(
        name="release",
        workflow="release.yml",
        job_id="validate",
        engine="direct-dind",
        build_only=True,
        description="Release validation image build only (never publishes or signs)",
        limitations=(
            "The online release readiness gate is skipped because no GitHub token is "
            "supplied; builds the validation image locally and never publishes."
        ),
    ),
}

ALIASES: dict[str, str] = {}
for _spec in JOBS.values():
    ALIASES[_spec.name] = _spec.name
    for _alias in _spec.aliases:
        ALIASES[_alias] = _spec.name

NOT_REPRODUCIBLE: dict[str, str] = {
    "dependency-review": "GitHub dependency-review service; its workflow action needs GitHub's API.",
    "pages-deploy": "GitHub Pages deployment (pages:write + id-token:write).",
    "release-publish": "Release registry publication, attestation and signing; never done locally.",
    "deepseek-review": "Posts a PR comment with a provider API key; never reproduced locally.",
    "triage": "Agentic PR backlog triage with GitHub write/token access.",
    "verified-review": "Posts a PR documentation comment using GitHub token.",
    "ci-required": "Aggregate of hosted sibling checks; cannot be reproduced outside GitHub.",
}


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _temp_path(prefix: str, suffix: str) -> Path:
    descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(descriptor)
    return Path(name)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _cache_root() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or tempfile.gettempdir()
    path = Path(base) / LOCK_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _windows_minimal_path() -> str:
    """Build a child PATH from the tools this wrapper actually launches."""
    directories: list[str] = []
    for executable in ("pwsh", "git", "node", "npm"):
        found = shutil.which(executable)
        if found:
            directories.append(str(Path(found).resolve().parent))
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    directories.extend([
        os.path.join(system_root, "System32"),
        system_root,
        os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0"),
    ])
    return ";".join(dict.fromkeys(directories))


def _windows_child_env(merged: dict[str, str], host_env: dict[str, str]) -> dict[str, str]:
    """Return a minimal child environment without unrelated host variables."""
    allowed = {key: host_env[key] for key in WINDOWS_SAFE_ENV_KEYS if key in host_env}
    allowed.update(merged)
    return allowed


# ---------------------------------------------------------------------------
# GitHub Actions expression subset
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
      \s+
    | (?P<string>'(?:[^']|'')*')
    | (?P<number>-?\d+(?:\.\d+)?)
    | (?P<op>\|\||&&|==|!=|<=|>=|[<>!(),.\[\]*])
    | (?P<ident>[A-Za-z_][A-Za-z0-9_-]*)
    """,
    re.VERBOSE,
)


class _ExprState:
    def __init__(self, workspace: Path | None = None, failed: bool = False, cancelled: bool = False):
        self.workspace = workspace
        self.failed = failed
        self.cancelled = cancelled


def _truthy(value: object) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value != ""
    if isinstance(value, (list, dict, tuple)):
        return len(value) > 0
    return True


def _gh_str(value: object) -> str:
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class _Expression:
    def __init__(self, text: str, context: dict, state: _ExprState):
        self.tokens: list[tuple[str, str]] = []
        position = 0
        while position < len(text):
            match = _TOKEN_RE.match(text, position)
            if not match:
                raise LocalCiError(f"Unsupported expression syntax near: {text[position:position + 30]!r}")
            position = match.end()
            if match.lastgroup:
                self.tokens.append((match.lastgroup, match.group(match.lastgroup)))
        self.index = 0
        self.context = context
        self.state = state

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def _take(self) -> tuple[str, str]:
        token = self._peek()
        if token is None:
            raise LocalCiError("Unexpected end of expression")
        self.index += 1
        return token

    def _accept(self, kind: str, value: str) -> bool:
        token = self._peek()
        if token and token[0] == kind and token[1] == value:
            self.index += 1
            return True
        return False

    def parse(self) -> object:
        value = self._or()
        if self._peek() is not None:
            raise LocalCiError(f"Unexpected expression token {self._peek()!r}")
        return value

    def _or(self) -> object:
        value = self._and()
        while self._accept("op", "||"):
            right = self._and()
            value = value if _truthy(value) else right
        return value

    def _and(self) -> object:
        value = self._comparison()
        while self._accept("op", "&&"):
            right = self._comparison()
            value = right if _truthy(value) else value
        return value

    def _comparison(self) -> object:
        value = self._unary()
        while True:
            token = self._peek()
            if not token or token[0] != "op" or token[1] not in {"==", "!=", "<", ">", "<=", ">="}:
                return value
            operator = self._take()[1]
            right = self._unary()
            left_value = value
            if operator == "==":
                value = _gh_str(left_value).lower() == _gh_str(right).lower() if isinstance(left_value, str) and isinstance(right, str) else left_value == right
            elif operator == "!=":
                value = _gh_str(left_value).lower() != _gh_str(right).lower() if isinstance(left_value, str) and isinstance(right, str) else left_value != right
            else:
                try:
                    left_number = float(left_value)
                    right_number = float(right)
                except (TypeError, ValueError):
                    value = False
                else:
                    value = {
                        "<": left_number < right_number,
                        ">": left_number > right_number,
                        "<=": left_number <= right_number,
                        ">=": left_number >= right_number,
                    }[operator]

    def _unary(self) -> object:
        if self._accept("op", "!"):
            return not _truthy(self._unary())
        return self._primary()

    def _primary(self) -> object:
        token = self._take()
        kind, value = token
        if kind == "string":
            return value[1:-1].replace("''", "'")
        if kind == "number":
            return float(value) if "." in value else int(value)
        if kind == "op":
            if value == "(":
                result = self._or()
                if not self._accept("op", ")"):
                    raise LocalCiError("Missing closing parenthesis in expression")
                return result
            raise LocalCiError(f"Unexpected expression operator {value!r}")
        if kind == "ident":
            lower = value.lower()
            if self._accept("op", "("):
                return self._call(lower)
            if lower == "true":
                return True
            if lower == "false":
                return False
            if lower == "null":
                return None
            return self._resolve_path(value)
        raise LocalCiError(f"Unsupported expression token {value!r}")

    def _call(self, name: str) -> object:
        arguments: list[object] = []
        if not self._accept("op", ")"):
            while True:
                arguments.append(self._or())
                if self._accept("op", ")"):
                    break
                if not self._accept("op", ","):
                    raise LocalCiError(f"Expected comma in call to {name}()")
        if name == "always":
            return True
        if name == "success":
            return not self.state.failed
        if name == "failure":
            return self.state.failed
        if name == "cancelled":
            return self.state.cancelled
        if name == "format":
            if not arguments:
                return ""
            template = _gh_str(arguments[0])
            for index, argument in enumerate(arguments[1:]):
                template = template.replace("{" + str(index) + "}", _gh_str(argument))
            return template
        if name == "fromjson":
            return json.loads(_gh_str(arguments[0])) if arguments else None
        if name == "tojson":
            return json.dumps(arguments[0] if arguments else None)
        if name == "contains":
            haystack, needle = (arguments + [None, None])[:2]
            if isinstance(haystack, (list, tuple)):
                return any(_gh_str(item).lower() == _gh_str(needle).lower() for item in haystack)
            return _gh_str(needle).lower() in _gh_str(haystack).lower()
        if name == "startswith":
            haystack, needle = (arguments + ["", ""])[:2]
            return _gh_str(haystack).lower().startswith(_gh_str(needle).lower())
        if name == "endswith":
            haystack, needle = (arguments + ["", ""])[:2]
            return _gh_str(haystack).lower().endswith(_gh_str(needle).lower())
        if name == "hashfiles":
            workspace = self.state.workspace
            if workspace is None:
                return ""
            digest = hashlib.sha256()
            found = False
            for pattern in arguments:
                for candidate in sorted(workspace.glob(_gh_str(pattern))):
                    if candidate.is_file():
                        digest.update(candidate.read_bytes())
                        found = True
            return digest.hexdigest() if found else ""
        raise LocalCiError(f"Unsupported expression function: {name}()")

    def _resolve_path(self, name: str) -> object:
        value: object = self.context.get(name.lower(), self.context.get(name))
        while True:
            token = self._peek()
            if token and token[0] == "op" and token[1] == ".":
                self._take()
                key = self._take()
                if key[0] != "ident" and not (key[0] == "op" and key[1] == "*"):
                    raise LocalCiError("Expected property name after '.'")
                value = self._property(value, key[1])
            elif token and token[0] == "op" and token[1] == "[":
                self._take()
                index = self._or()
                if not self._accept("op", "]"):
                    raise LocalCiError("Missing closing ']' in expression")
                value = self._property(value, _gh_str(index))
            else:
                return value

    @staticmethod
    def _property(value: object, key: str) -> object:
        if value is None:
            return None
        if isinstance(value, dict):
            if key in value:
                return value[key]
            lowered = {str(k).lower(): v for k, v in value.items()}
            return lowered.get(key.lower())
        if isinstance(value, (list, tuple)):
            if key == "*":
                return list(value)
            try:
                return value[int(key)]
            except (ValueError, IndexError):
                return None
        if isinstance(value, str) and key == "length":
            return len(value)
        return getattr(value, key, None)


def eval_expression(text: str, context: dict, state: _ExprState, *, is_condition: bool = False) -> object:
    source = str(text).strip()
    if source.startswith("${{") and source.endswith("}}"):
        source = source[3:-2].strip()
    if not is_condition and "${{" not in source:
        return source
    return _Expression(source, context, state).parse()


_EXPR_RE = re.compile(r"\$\{\{(.*?)\}\}", re.S)


def render(value: object, context: dict, state: _ExprState) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (dict, list)):
        return json.dumps(value)
    else:
        text = str(value)

    def replace(match: re.Match[str]) -> str:
        return _gh_str(_Expression(match.group(1).strip(), context, state).parse())

    return _EXPR_RE.sub(replace, text)


def should_run(step: dict, context: dict, state: _ExprState) -> bool:
    condition = step.get("if")
    if condition is None or str(condition).strip() == "":
        return not state.failed
    text = str(condition).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    try:
        result = _Expression(text, context, state).parse()
    except LocalCiError:
        if "always()" in text:
            return True
        raise
    return _truthy(result)


# ---------------------------------------------------------------------------
# Shell/docker helpers
# ---------------------------------------------------------------------------


def _run_capture(command: list[str], *, cwd: Path | None = None, env: dict | None = None,
                 timeout: int | None = None, check: bool = False) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command, cwd=str(cwd) if cwd else None, env=env, text=True,
        encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, check=False,
    )
    if check and result.returncode != 0:
        raise LocalCiError(
            f"Command failed ({result.returncode}): {' '.join(command)}\n{result.stderr[-800:]}"
        )
    return result


def _kill_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            process.terminate()
        except OSError:
            pass


def _stream(command: list[str], log_path: Path, *, cwd: Path | None = None,
            env: dict | None = None, timeout: int | None = None,
            echo: bool = True, prefix: str = "") -> tuple[int, bool]:
    """Run a command, streaming combined output to the terminal and a log file."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(
        command, cwd=str(cwd) if cwd else None, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    timed_out = False

    def on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _kill_tree(process)

    timer = threading.Timer(timeout, on_timeout) if timeout else None
    if timer:
        timer.daemon = True
        timer.start()
    try:
        assert process.stdout is not None
        with log_path.open("a", encoding="utf-8") as log:
            for line in process.stdout:
                text = line.rstrip("\r\n")
                log.write(text + "\n")
                log.flush()
                if echo:
                    print(prefix + text, flush=True)
        return_code = process.wait()
    finally:
        if timer:
            timer.cancel()
    return return_code, timed_out


def _docker(*args: str, capture: bool = True, check: bool = False,
            timeout: int = 120) -> subprocess.CompletedProcess[str]:
    command = ["docker", *args]
    if capture:
        return _run_capture(command, timeout=timeout, check=check)
    return subprocess.run(command, text=True, encoding="utf-8", errors="replace",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, check=check)


def _docker_ok(*args: str) -> bool:
    result = _docker(*args)
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Safety helpers: lock, runner load, labels, cleanup watchdog
# ---------------------------------------------------------------------------


@contextmanager
def job_lock(wait: bool = False, poll_seconds: float = 5.0):
    directory = _cache_root()
    lock_path = directory / "job.lock"
    info_path = directory / "job.lock.info"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            while True:
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if not wait:
                        detail = info_path.read_text("utf-8", errors="replace") if info_path.exists() else ""
                        raise LocalCiError(
                            "Another local CI job is running. "
                            f"Lock: {lock_path}. {detail.strip()}"
                        )
                    time.sleep(poll_seconds)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
                    acquired = True
                    break
                except OSError:
                    if not wait:
                        detail = info_path.read_text("utf-8", errors="replace") if info_path.exists() else ""
                        raise LocalCiError(
                            "Another local CI job is running. "
                            f"Lock: {lock_path}. {detail.strip()}"
                        )
                    time.sleep(poll_seconds)
        info_path.write_text(
            f"pid={os.getpid()} started={_utc_now()} job={os.environ.get('MJOBS_LOCAL_CI_LOCK_JOB', '')}\n",
            encoding="utf-8",
        )
        yield
    finally:
        if acquired:
            try:
                info_path.unlink(missing_ok=True)
            except OSError:
                pass
            if os.name == "nt":
                import msvcrt
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
        os.close(descriptor)


def small_runner_load(cpu_threshold: float = 10.0) -> tuple[int, list[str]]:
    """Return (total Zoomies runner containers, names that appear to serve a job)."""
    result = _docker("ps", "--filter", "name=zoomies-2vcpu-4gb-", "--format", "{{.ID}}\t{{.Names}}")
    if result.returncode != 0:
        return 0, []
    busy: list[str] = []
    containers: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        if "\t" in line:
            container_id, name = line.split("\t", 1)
            containers.append((container_id, name))
    if not containers:
        return 0, busy
    ids = [container_id for container_id, _ in containers]
    stats = _docker("stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}", *ids)
    cpu_by_name: dict[str, float] = {}
    for line in stats.stdout.splitlines():
        if "\t" in line:
            name, value = line.split("\t", 1)
            match = re.match(r"\s*([0-9.]+)%", value)
            if match:
                cpu_by_name[name.lstrip("/")] = float(match.group(1))
    for container_id, name in containers:
        top = _docker("top", container_id, "-eo", "pid,comm")
        commands = set()
        if top.returncode == 0:
            for line in top.stdout.splitlines()[1:]:
                parts = line.split(None, 1)
                if len(parts) == 2:
                    commands.add(parts[1].strip())
        if "Runner.Worker" in commands or cpu_by_name.get(name, 0.0) > cpu_threshold:
            busy.append(name)
    return len(containers), busy


def _labels(job: str, token: str, expires: int) -> list[str]:
    return [
        "--label", f"com.mjobs.local-ci.owner=local-ci",
        "--label", f"com.mjobs.local-ci.job={job}",
        "--label", f"com.mjobs.local-ci.token={token}",
        "--label", f"com.mjobs.local-ci.expires={expires}",
    ]


def _watchdog_cleanup(token: str, containers: list[str], networks: list[str], deadline: float) -> int:
    remaining = deadline - time.time()
    if remaining > 0:
        time.sleep(remaining)
    problems: list[str] = []
    for container_id in containers:
        if not container_id:
            continue
        inspect = _docker("inspect", "--format", '{{index .Config.Labels "com.mjobs.local-ci.token"}}', container_id)
        if inspect.returncode != 0:
            continue
        if inspect.stdout.strip() != token:
            problems.append(f"ownership mismatch for container {container_id}")
            continue
        removal = _docker("rm", "-f", container_id)
        if removal.returncode != 0 or _docker_ok("inspect", container_id):
            problems.append(f"could not remove expired container {container_id}")
    for network in networks:
        if not network:
            continue
        inspect = _docker("network", "inspect", "--format", '{{index .Labels "com.mjobs.local-ci.token"}}', network)
        if inspect.returncode != 0:
            continue
        if inspect.stdout.strip() != token:
            problems.append(f"ownership mismatch for network {network}")
            continue
        removal = _docker("network", "rm", network)
        if removal.returncode != 0:
            problems.append(f"could not remove expired network {network}")
    if problems:
        print("MANUAL_REVIEW_REQUIRED " + "; ".join(problems), file=sys.stderr)
        return 3
    return 0


def _start_watchdog(token: str, containers: list[str], networks: list[str], deadline: int) -> subprocess.Popen | None:
    script = (
        "import sys; from tools.dev.local_ci import _watchdog_cleanup; "
        "sys.exit(_watchdog_cleanup(sys.argv[1], [v for v in sys.argv[2].split(',') if v], "
        "[v for v in sys.argv[3].split(',') if v], float(sys.argv[4])))"
    )
    command = [
        sys.executable, "-c", script, token,
        ",".join(containers), ",".join(networks), str(deadline),
    ]
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.Popen(
            command, cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True,
        )
    except OSError:
        return None


def _remove_exact(containers: list[str], networks: list[str], token: str) -> list[str]:
    problems: list[str] = []
    for container_id in reversed([c for c in containers if c]):
        inspect = _docker("inspect", "--format", '{{index .Config.Labels "com.mjobs.local-ci.token"}}', container_id)
        if inspect.returncode != 0:
            continue
        if inspect.stdout.strip() != token:
            problems.append(f"ownership mismatch for container {container_id}")
            continue
        result = _docker("rm", "-f", container_id)
        if result.returncode != 0 or _docker_ok("inspect", container_id):
            problems.append(f"container removal not proven: {container_id}")
    for network in reversed([n for n in networks if n]):
        inspect = _docker("network", "inspect", "--format", '{{index .Labels "com.mjobs.local-ci.token"}}', network)
        if inspect.returncode != 0:
            continue
        if inspect.stdout.strip() != token:
            problems.append(f"ownership mismatch for network {network}")
            continue
        result = _docker("network", "rm", network)
        if result.returncode != 0:
            problems.append(f"network removal not proven: {network}")
    return problems


# ---------------------------------------------------------------------------
# Repository staging and workflow loading
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> str:
    result = _run_capture(["git", "-C", str(repo), *args], timeout=180)
    if check and result.returncode != 0:
        raise LocalCiError(f"git {' '.join(args)} failed: {result.stderr[-800:]}")
    return result.stdout


def _ensure_repo_cache(repo: Path, cache: Path) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not (cache / "HEAD").is_file():
        result = _run_capture(
            ["git", "clone", "--no-local", "--mirror", "--quiet", str(repo), str(cache)],
            timeout=300,
        )
        if result.returncode != 0:
            raise LocalCiError(f"Could not create local staging cache: {result.stderr[-800:]}")
        return
    _run_capture(["git", "-C", str(cache), "remote", "set-url", "origin", str(repo)], timeout=60)
    result = _run_capture(["git", "-C", str(cache), "fetch", "--quiet", "--prune", "origin"], timeout=300)
    if result.returncode != 0:
        # Cache might be from another repository or corrupt; recreate from scratch.
        shutil.rmtree(cache, ignore_errors=True)
        result = _run_capture(
            ["git", "clone", "--no-local", "--mirror", "--quiet", str(repo), str(cache)],
            timeout=300,
        )
        if result.returncode != 0:
            raise LocalCiError(f"Could not refresh local staging cache: {result.stderr[-800:]}")


def _overlay_worktree(repo: Path, staged: Path) -> None:
    modified = _git(repo, "diff", "--name-only", "-z", "HEAD")
    untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    paths = {p for p in modified.split("\0") if p} | {p for p in untracked.split("\0") if p}
    for relative in sorted(paths):
        name = Path(relative).name
        if name in SENSITIVE_STAGE_NAMES or name == ".env" or (
            name.startswith(".env.") and name != ".env.example"
        ):
            continue
        source = repo / relative
        target = staged / relative
        if source.is_file() or source.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            shutil.copy2(source, target, follow_symlinks=False)
        elif target.exists():
            target.unlink()


def stage_repo(repo: Path, destination: Path) -> list[str]:
    """Create a self-contained clone of the current worktree at HEAD."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    cache = _cache_root() / "repo-cache.git"
    _ensure_repo_cache(repo, cache)
    result = _run_capture(
        ["git", "clone", "--local", "--quiet", "--no-checkout", str(cache), str(destination)],
        timeout=180,
    )
    if result.returncode != 0:
        raise LocalCiError(f"Could not stage repository: {result.stderr[-800:]}")
    # Match GitHub's Linux checkout: never convert line endings based on the
    # Windows host's core.autocrlf setting (Prettier and shell scripts expect LF).
    _git(destination, "config", "core.autocrlf", "false")
    _git(destination, "config", "core.eol", "lf")
    _git(destination, "checkout", "--quiet", "--detach", head)
    _git(destination, "remote", "set-url", "origin", f"https://github.com/{GITHUB_REPOSITORY}.git", check=False)
    _overlay_worktree(repo, destination)
    return [head, branch]


def load_workflow_job(stage_root: Path, spec: JobSpec) -> tuple[dict, dict]:
    if yaml is None:
        raise LocalCiError("PyYAML is required to read workflow files (pip install PyYAML==6.0.3).")
    workflow_path = stage_root / ".github" / "workflows" / spec.workflow
    if not workflow_path.is_file():
        raise LocalCiError(f"Workflow file not found: {workflow_path}")
    document = yaml.safe_load(workflow_path.read_text("utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
        raise LocalCiError(f"Invalid workflow file: {workflow_path}")
    job = document["jobs"].get(spec.job_id)
    if not isinstance(job, dict):
        raise LocalCiError(f"Job {spec.job_id!r} not found in {spec.workflow}")
    return document, job


def _step_label(step: dict, index: int) -> str:
    name = step.get("name")
    if name:
        return str(name)
    if step.get("uses"):
        return "Use " + str(step["uses"])
    first_line = str(step.get("run", "")).strip().splitlines()
    return first_line[0][:80] if first_line else f"Step {index + 1}"


def _context_base(stage: Path, head: str, branch: str, *, windows: bool = False,
                  event_ref: str | None = None) -> dict:
    now = _dt.datetime.now(_dt.timezone.utc)
    workspace = str(stage) if windows else "/github/workspace"
    reference = event_ref or f"refs/heads/{branch}"
    reference_name = reference.rsplit("/", 1)[-1]
    return {
        "github": {
            "sha": head,
            "ref": reference,
            "ref_name": reference_name,
            "event_name": "workflow_dispatch",
            "repository": GITHUB_REPOSITORY,
            "repository_owner": "M-TechLabs",
            "workspace": workspace,
            "run_id": "1",
            "run_number": "1",
            "run_attempt": "1",
            "actor": "local",
            "server_url": "https://github.com",
            "workflow": "",
            "job": "",
            "event": {},
            "base_ref": "",
            "head_ref": "",
            "token": "",
        },
        "runner": {
            "os": "Windows" if windows else "Linux",
            "arch": "X64",
            "temp": str(stage / ".local-ci-temp") if windows else "/var/run/local-ci/temp",
            "tool_cache": "C:\\hostedtoolcache\\windows" if windows else "/opt/hostedtoolcache",
        },
        "env": {},
        "vars": {"MJOBS_LINUX_RUNS_ON": "hosted", "MJOBS_PYTHON_RUNS_ON": "hosted"},
        "inputs": {"shards": "8", "postgres_template": False},
        "matrix": {},
        "strategy": {"job-total": 0, "job-index": 0, "matrix-index": 0, "fail-fast": False},
        "steps": {},
        "needs": {},
        "job": {"status": "success"},
        "secrets": {},
        "_now": now,
    }


def _parse_env_lines(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    lines = text.replace("\r\n", "\n").splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line or line.startswith("#"):
            continue
        line = line.lstrip("\ufeff")
        delimiter_match = re.match(r"^([^=]+)<<(.+)$", line)
        if delimiter_match:
            key, delimiter = delimiter_match.group(1), delimiter_match.group(2)
            values: list[str] = []
            while index < len(lines) and lines[index] != delimiter:
                values.append(lines[index])
                index += 1
            index += 1
            result[key] = "\n".join(values)
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


def _parse_path_lines(text: str) -> list[str]:
    return [line.strip() for line in text.replace("\r\n", "\n").splitlines() if line.strip()]


def _json_safe(value: object) -> object:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


# ---------------------------------------------------------------------------
# Shared step reporting
# ---------------------------------------------------------------------------


@dataclass
class StepResult:
    name: str
    kind: str
    status: str
    duration_seconds: float
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "duration_seconds": round(self.duration_seconds, 3),
            "note": self.note,
        }


@dataclass
class RunReport:
    job: str
    workflow: str
    job_id: str
    engine: str
    head: str
    branch: str
    base: str
    image: str
    started_at: str
    finished_at: str = ""
    elapsed_seconds: float = 0.0
    result: str = "NOT_RUN"
    exit_code: int | None = None
    nodes: dict = field(default_factory=dict)
    steps: list[StepResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    log_path: str = ""
    engine_attempts: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "job": self.job,
            "workflow": self.workflow,
            "job_id": self.job_id,
            "engine": self.engine,
            "engine_attempts": self.engine_attempts,
            "head": self.head,
            "branch": self.branch,
            "base": self.base,
            "image": self.image,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "result": self.result,
            "exit_code": self.exit_code,
            "nodes": _json_safe(self.nodes),
            "steps": [step.to_dict() for step in self.steps],
            "notes": self.notes,
            "skipped": self.skipped,
            "artifacts": self.artifacts,
            "log_path": self.log_path,
        }


def _write_report(report: RunReport, report_path: Path | None) -> Path:
    directory = ROOT / "outputs" / "local-ci"
    directory.mkdir(parents=True, exist_ok=True)
    if report_path is None:
        stamp = report.started_at.replace(":", "").replace("-", "").replace("T", "-")
        report_path = directory / f"{stamp}-{report.job}.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return report_path


def _artifact_dir(report: RunReport, suffix: str) -> Path:
    stem = Path(report.log_path).stem if report.log_path else f"{report.job}-{suffix}"
    directory = ROOT / "outputs" / "local-ci" / "artifacts" / f"{stem}-{suffix}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _collect_junit_counts(directory: Path, report: RunReport) -> dict:
    counts: dict = {}
    if not directory.exists():
        return counts
    documents: list[tuple[str, bytes]] = []
    for path in sorted(directory.rglob("*.xml")):
        relative = str(path.relative_to(directory)).replace("\\", "/")
        try:
            documents.append((relative, path.read_bytes()))
        except OSError:
            continue
    for archive in sorted(directory.rglob("*.zip")):
        relative_zip = str(archive.relative_to(directory)).replace("\\", "/")
        try:
            with zipfile.ZipFile(archive) as package:
                for info in package.infolist():
                    if info.filename.lower().endswith(".xml") and info.file_size <= 20 * 1024 * 1024:
                        documents.append((f"{relative_zip}!{info.filename}", package.read(info)))
        except (OSError, zipfile.BadZipFile):
            continue
    for relative, payload in documents:
        try:
            root = _ET.fromstring(payload)
        except _ET.ParseError:
            continue
        testcases = list(root.iter("testcase"))
        if root.tag not in {"testsuite", "testsuites"} or not testcases:
            continue
        counts[relative] = {
            "tests": len(testcases),
            "failures": sum(1 for _ in root.iter("failure")),
            "errors": sum(1 for _ in root.iter("error")),
            "skipped": sum(1 for _ in root.iter("skipped")),
        }
    report.nodes.update(counts)
    files = sorted(
        str(path.relative_to(directory)).replace("\\", "/")
        for path in directory.rglob("*") if path.is_file()
    )
    report.artifacts = files[:200]
    return counts


def _extract_log_summaries(log_path: Path, report: RunReport) -> None:
    if not log_path.is_file() or report.nodes:
        return
    lines = log_path.read_text("utf-8", errors="replace").splitlines()[-400:]
    summaries: list[str] = []
    for line in lines:
        stripped = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        if re.search(r"^\{\"ok\":(?:true|false),\"passed\":\d+", stripped):
            summaries.append(stripped)
        elif re.search(r"(?:=+ .*\b\d+ (?:passed|failed|skipped|error)\b.* =+|^Tests\s+\d+|^\s*\d+ passed(?:, \d+ failed)?(?:, \d+ skipped)?(?: in [0-9.]+s)?$)", stripped):
            summaries.append(stripped)
    if summaries:
        report.nodes["log_summaries"] = summaries[-8:]


def _record_step(report: RunReport, name: str, kind: str, started: float, status: str, note: str = "") -> None:
    report.steps.append(StepResult(name, kind, status, time.monotonic() - started, note))


# ---------------------------------------------------------------------------
# act engine
# ---------------------------------------------------------------------------


def find_act(explicit: str | None = None) -> str:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("MJOBS_ACT_PATH"):
        candidates.append(Path(os.environ["MJOBS_ACT_PATH"]))
    exe = "act.exe" if os.name == "nt" else "act"
    found = shutil.which("act")
    if found:
        candidates.append(Path(found))
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Programs" / "act" / exe)
    candidates.extend([Path.home() / ".local" / "bin" / exe, Path("C:/Tools/bin") / exe])
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise LocalCiError(
        f"act was not found. Install the free Windows release (e.g. v0.2.99 "
        f"act_Windows_x86_64.zip) to {Path(os.environ.get('LOCALAPPDATA', '~')) / 'Programs' / 'act' / exe} "
        "or pass --act-path."
    )


def build_act_command(act: str, stage: Path, spec: JobSpec, image: str, shard: int,
                      artifact_dir: Path, *, cpus: str = "2", memory: str = "4g",
                      artifact_port: int | None = None, io_dir: Path | None = None) -> list[str]:
    command = [
        act, "workflow_dispatch",
        "-C", str(stage),
        "-W", str(stage / ".github" / "workflows" / spec.workflow),
        "-j", spec.job_id,
        "-P", f"ubuntu-24.04={image}",
        "--pull=false",
        "--container-architecture", "linux/amd64",
        "--container-daemon-socket", "-",
        "--container-options-policy", "restrict",
        "--container-options", f"--cpus={cpus} --memory={memory}",
        "--rm",
        "--var", "MJOBS_LINUX_RUNS_ON=hosted",
        "--env", "CI=true",
        "--concurrent-jobs", "1",
        "--artifact-server-path", str(artifact_dir),
        "--artifact-server-addr", "127.0.0.1",
        "--artifact-server-port", str(artifact_port or _free_tcp_port()),
        "--no-cache-server",
    ]
    if io_dir is not None:
        command.extend([
            "--secret-file", str(io_dir / "secrets"),
            "--var-file", str(io_dir / "vars"),
            "--env-file", str(io_dir / "env"),
            "--input-file", str(io_dir / "input"),
        ])
    if spec.supports_shard:
        command.extend(["--matrix", f"shard:{shard}"])
    return command


_ACT_RELAY_CODE = """
import select, socket, socketserver, sys
listen_port = int(sys.argv[1]); target_host = sys.argv[2]; target_port = int(sys.argv[3])
class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = socket.create_connection((target_host, target_port), timeout=10)
        socks = [self.request, upstream]
        try:
            while True:
                ready, _, _ = select.select(socks, [], [], 120)
                if not ready:
                    break
                for current in ready:
                    data = current.recv(65536)
                    if not data:
                        return
                    (upstream if current is self.request else self.request).sendall(data)
        finally:
            upstream.close()
class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
Server(("0.0.0.0", listen_port), Handler).serve_forever()
""".strip()


def _start_act_relay(image: str, port: int, token: str, job: str, deadline: int) -> str:
    name = f"mjobs-local-ci-actrelay-{token}"
    encoded = base64.b64encode(_ACT_RELAY_CODE.encode("utf-8")).decode("ascii")
    command = [
        "docker", "run", "-d", "--name", name,
        "--network", "host", "--restart", "no",
        "--cpus", "0.25", "--memory", "128m",
        *_labels(job, token, deadline),
        "--entrypoint", "python", image, "-c",
        f"import base64; exec(base64.b64decode('{encoded}'))",
        str(port), "host.docker.internal", str(port),
    ]
    created = _run_capture(command, timeout=120)
    if created.returncode != 0:
        raise LocalCiError(f"Could not start act artifact relay: {created.stderr[-800:]}")
    container_id = created.stdout.strip()
    deadline_at = time.monotonic() + 10
    while time.monotonic() < deadline_at:
        probe = _docker(
            "exec", container_id, "python", "-c",
            f"import socket; s=socket.create_connection(('127.0.0.1',{port}),2); s.close(); print('ready')",
        )
        if probe.returncode == 0:
            return container_id
        time.sleep(0.25)
    logs = _docker("logs", "--tail", "20", container_id)
    _docker("rm", "-f", container_id)
    raise LocalCiError(f"act artifact relay did not start: {logs.stdout[-800:]}")


def run_act_engine(stage: Path, spec: JobSpec, options: argparse.Namespace,
                   report: RunReport, log_path: Path) -> tuple[int, bool]:
    act = find_act(options.act_path)
    image_check = _docker("image", "inspect", options.image)
    if image_check.returncode != 0:
        raise LocalCiError(
            f"Runner image {options.image!r} is not present locally. "
            "Build it from ops/local-runners/image (Stage 2 / PR #1975 owns it)."
        )
    artifact_dir = _artifact_dir(report, "act")
    artifact_port = _free_tcp_port()
    token = secrets.token_hex(6)
    deadline = int(time.time()) + LEASE_SECONDS
    relay_id = _start_act_relay(options.image, artifact_port, token, spec.name, deadline)
    relay_watchdog = _start_watchdog(token, [relay_id], [], deadline)
    io_dir = Path(tempfile.mkdtemp(prefix="mjobs-act-io-"))
    for name in ("secrets", "vars", "env", "input"):
        (io_dir / name).write_text("", encoding="utf-8")
    command = build_act_command(
        act, stage, spec, options.image, options.shard, artifact_dir,
        cpus=options.cpus, memory=options.memory, artifact_port=artifact_port,
        io_dir=io_dir,
    )
    report.notes.append("act command: " + " ".join(shlex.quote(part) for part in command))
    version = _run_capture([act, "--version"], timeout=30).stdout.strip()
    report.notes.append(f"act version: {version}")
    started = time.monotonic()
    try:
        return_code, timed_out = _stream(
            command, log_path, cwd=stage, timeout=options.act_timeout, echo=True,
        )
    finally:
        if relay_watchdog is not None:
            try:
                relay_watchdog.terminate()
            except OSError:
                pass
        problems = _remove_exact([relay_id], [], token)
        if problems:
            report.notes.append("act artifact relay cleanup problems: " + "; ".join(problems))
        shutil.rmtree(io_dir, ignore_errors=True)
    _collect_junit_counts(artifact_dir, report)
    elapsed = time.monotonic() - started
    _record_step(report, "act job container run", "act", started,
                 "TIMEOUT" if timed_out else ("PASS" if return_code == 0 else "FAIL"),
                 f"{elapsed:.1f}s")
    if timed_out:
        report.notes.append(f"act exceeded the {options.act_timeout}s timeout")
    return return_code, timed_out


_ACT_INFRA_PATTERNS = (
    "panic:",
    "not located inside a git repository",
    "upload-pack: not our ref",
    "failed to download action",
    "unable to locate action",
    "error: failed to",
    "job-total",
)


def _act_looks_like_infrastructure_failure(log_path: Path) -> bool:
    if not log_path.is_file():
        return False
    text = log_path.read_text("utf-8", errors="replace").lower()
    return any(pattern in text for pattern in _ACT_INFRA_PATTERNS)


# ---------------------------------------------------------------------------
# Direct Linux engine (workflow steps inside runner image)
# ---------------------------------------------------------------------------


class _DirectContext:
    def __init__(self, stage: Path, spec: JobSpec, options: argparse.Namespace,
                 report: RunReport, log_path: Path, head: str, branch: str,
                 job: dict, *, windows: bool = False, container: str | None = None):
        self.stage = stage
        self.spec = spec
        self.options = options
        self.report = report
        self.log_path = log_path
        self.head = head
        self.branch = branch
        self.job = job
        self.windows = windows
        self.container = container
        self.token = secrets.token_hex(6)
        self.event_ref = getattr(options, "event_ref", "") or f"refs/heads/{branch}"
        self.event_ref_name = self.event_ref.rsplit("/", 1)[-1]
        self.context = _context_base(stage, head, branch, windows=windows,
                                     event_ref=self.event_ref)
        self.context["matrix"] = {"shard": options.shard} if spec.supports_shard else {}
        if spec.supports_shard:
            count = spec.shard_count
            self.context["strategy"] = {
                "job-total": count,
                "job-index": options.shard,
                "matrix-index": options.shard,
                "fail-fast": False,
            }
        if spec.name in {"compose", "devcontainer"}:
            self.context["needs"] = {"changes": {"result": "success", "outputs": {"heavy": "true"}}}
        self.path_prefix: list[str] = []
        self.base_env: dict[str, str] = {}
        self.job_env: dict[str, str] = {}
        self.step_env: dict[str, str] = {}
        self.state = _ExprState(workspace=stage)
        self.current_timeout: float | None = None
        self._prepare_base_env()
        self._evaluate_job_env()

    def _prepare_base_env(self) -> None:
        if self.windows:
            temp = self.stage / ".local-ci-temp"
            temp.mkdir(parents=True, exist_ok=True)
            self.env_dir = temp
            workspace = str(self.stage)
            runner_temp = str(self.env_dir / "temp")
        else:
            self.env_dir = Path("/var/run/local-ci")
            workspace = "/github/workspace"
            # Avoid /var/run (a symlink to /run on Ubuntu) under RUNNER_TEMP:
            # the backup acceptance refuses destinations with a symlink ancestor.
            runner_temp = "/tmp/mjobs-local-ci/temp"
        self.base_env = {
            "CI": "true",
            "GITHUB_ACTIONS": "true",
            "GITHUB_SHA": self.head,
            "GITHUB_REF": self.event_ref,
            "GITHUB_REF_NAME": self.event_ref_name,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": GITHUB_REPOSITORY,
            "GITHUB_REPOSITORY_OWNER": "M-TechLabs",
            "GITHUB_RUN_ID": "1",
            "GITHUB_RUN_NUMBER": "1",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_ACTOR": "local",
            "GITHUB_WORKSPACE": workspace,
            "GITHUB_ENV": str(self.env_dir / "github_env") if self.windows else "/var/run/local-ci/github_env",
            "GITHUB_OUTPUT": str(self.env_dir / "github_output") if self.windows else "/var/run/local-ci/github_output",
            "GITHUB_STEP_SUMMARY": str(self.env_dir / "github_summary") if self.windows else "/var/run/local-ci/github_summary",
            "GITHUB_PATH": str(self.env_dir / "github_path") if self.windows else "/var/run/local-ci/github_path",
            "RUNNER_TEMP": runner_temp,
            "RUNNER_OS": "Windows" if self.windows else "Linux",
            "RUNNER_ARCH": "X64",
            "HOME": str(self.env_dir) if self.windows else "/home/runner",
            "LANG": "en_US.UTF-8",
            "PATH": (
                "/opt/hostedtoolcache/Python/3.12.16/x64/bin:"
                "/opt/hostedtoolcache/node/24.24.0/x64/bin:"
                "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
                if not self.windows else _windows_minimal_path()
            ),
        }
        if self.windows:
            self.base_env["LOCALAPPDATA"] = str(self.env_dir / "localappdata")
            self.base_env["USERPROFILE"] = str(self.env_dir)
            self.base_env["APPDATA"] = str(self.env_dir / "appdata")
            self.base_env["TEMP"] = str(self.env_dir / "temp")
            self.base_env["TMP"] = str(self.env_dir / "temp")
        self.context["github"]["workflow"] = self.spec.workflow
        self.context["github"]["job"] = self.spec.job_id
        self.context["runner"]["temp"] = runner_temp

    def _evaluate_job_env(self) -> None:
        raw_env = self.job.get("env") or {}
        if not isinstance(raw_env, dict):
            return
        self.context["env"] = dict(self.job_env)
        for key, value in raw_env.items():
            rendered = render(value, self.context, self.state)
            self.job_env[str(key)] = rendered
        self.context["env"] = dict(self.job_env)

    def render_step_env(self, step: dict) -> None:
        self.context["env"] = dict(self.job_env)
        self.step_env = {}
        raw_env = step.get("env") or {}
        if isinstance(raw_env, dict):
            for key, value in raw_env.items():
                rendered = render(value, self.context, self.state)
                self.step_env[str(key)] = rendered
                self.context["env"][str(key)] = rendered

    def merge_env_file(self, lines: list[str]) -> None:
        values = _parse_env_lines("\n".join(lines))
        self.job_env.update(values)
        self.context["env"] = dict(self.job_env)

    def run_step_script(self, script: str, env: dict[str, str], working_dir: str | None = None,
                        timeout: int | None = None) -> int:
        raise NotImplementedError

    def read_env_files(self) -> None:
        raise NotImplementedError

    def truncate_output(self) -> None:
        raise NotImplementedError

    def run_uses(self, step: dict, index: int, step_name: str) -> tuple[int, str, str]:
        uses = str(step.get("uses", ""))
        action = uses.split("@", 1)[0]
        with_data = step.get("with") or {}
        if action == "actions/checkout":
            return 0, "skipped", "local staged worktree is already checked out at HEAD"
        if action == "actions/setup-python":
            if self.windows:
                return 0, "skipped", "host Python selected by wrapper"
            prefix = self._container_toolcache_python(str(with_data.get("python-version", "3.12")))
            if not prefix:
                return 1, "failed", "no matching Python in /opt/hostedtoolcache"
            self.path_prefix.append(prefix)
            return 0, "ok", f"using {prefix}"
        if action == "actions/setup-node":
            if self.windows:
                actual = _run_capture(["node", "--version"], timeout=30).stdout.strip()
                return 0, "skipped", f"host node {actual} selected by wrapper"
            prefix = self._container_toolcache_node(str(with_data.get("node-version", "24")))
            if not prefix:
                return 1, "failed", "no matching Node in /opt/hostedtoolcache"
            self.path_prefix.append(prefix)
            return 0, "ok", f"using {prefix}"
        if action in {"actions/upload-artifact", "actions/download-artifact",
                      "actions/upload-pages-artifact", "actions/pages"}:
            return 0, "skipped", "artifact service not reproduced locally"
        if action == "docker/setup-buildx-action":
            rc = self._run_container_command("docker version --format '{{.Server.Version}}'")
            return (0 if rc == 0 else rc), "ok" if rc == 0 else "failed", "private Docker daemon"
        if action == "docker/build-push-action":
            return self._run_build_push_action(step_name, with_data)
        if action == "devcontainers/ci":
            command = str(with_data.get("runCmd", ""))
            if not command.strip():
                return 1, "failed", "devcontainers/ci step has no runCmd"
            rc = self.run_step_script(command, {**self.step_env}, timeout=None)
            return (0 if rc == 0 else rc), ("ok" if rc == 0 else "failed"), "ran runCmd in runner image (devcontainer action approximated)"
        return 1, "failed", f"unsupported action in direct engine: {uses}"

    def _run_container_command(self, command: str) -> int:
        raise NotImplementedError

    def _run_build_push_action(self, step_name: str, with_data: dict) -> tuple[int, str, str]:
        raise NotImplementedError

    def _container_toolcache_python(self, version: str) -> str:
        directory = Path(version) if "." in version else Path(version)
        script = (
            "ls -1 /opt/hostedtoolcache/Python 2>/dev/null | "
            f"grep -E '^{re.escape(directory.name)}' | sort -V | tail -1"
        )
        result = _docker("exec", self.container or "", "bash", "-lc", script)
        version_dir = result.stdout.strip()
        if not version_dir:
            return ""
        return f"/opt/hostedtoolcache/Python/{version_dir}/x64/bin"

    def _container_toolcache_node(self, version: str) -> str:
        script = (
            "ls -1 /opt/hostedtoolcache/node 2>/dev/null | "
            f"grep -E '^{re.escape(version)}\\.' | sort -V | tail -1"
        )
        result = _docker("exec", self.container or "", "bash", "-lc", script)
        version_dir = result.stdout.strip()
        if not version_dir:
            return ""
        return f"/opt/hostedtoolcache/node/{version_dir}/x64/bin"

    def effective_env(self, extra: dict | None = None) -> dict[str, str]:
        env = dict(self.base_env)
        env.update(self.job_env)
        env.update(self.step_env)
        if extra:
            env.update(extra)
        if self.path_prefix:
            path = env.get("PATH", "")
            separator = ";" if self.windows else ":"
            prefix = separator.join(self.path_prefix)
            env["PATH"] = f"{prefix}{separator}{path}" if path else prefix
        return env


class _DockerDirectContext(_DirectContext):
    """Execute a workflow job's steps in one runner-image container."""

    def __init__(self, stage: Path, spec: JobSpec, options: argparse.Namespace,
                 report: RunReport, log_path: Path, head: str, branch: str,
                 job: dict, *, dind: bool = False, services: dict | None = None):
        super().__init__(stage, spec, options, report, log_path, head, branch, job,
                         windows=False, container=None)
        self.dind = dind
        self.services_config = services or {}
        self.containers: list[str] = []
        self.networks: list[str] = []
        self.job_container = ""
        self.dind_container = ""
        self.dind_name = ""
        self.network_name = ""
        self.watchdog: subprocess.Popen | None = None
        self._watchdog_warned = False
        self.deadline = int(time.time()) + LEASE_SECONDS
        self.image = options.image
        self.dind_image = options.dind_image

    def start_services(self) -> None:
        names: dict[str, str] = {}
        for service_name, service in self.services_config.items():
            if not isinstance(service, dict):
                continue
            container_name, args = self._service_run_args(service_name, service)
            created = _docker(*args)
            if created.returncode != 0:
                raise LocalCiError(
                    f"Could not start service {service_name}: {created.stderr[-800:]}"
                )
            container_id = created.stdout.strip()
            self.containers.append(container_id)
            self._arm_watchdog()
            names[service_name] = container_id
        for service_name, container_id in names.items():
            self._wait_service_healthy(service_name, container_id)

    def _service_run_args(self, service_name: str, service: dict) -> tuple[str, list[str]]:
        image = str(service.get("image", ""))
        if not image:
            raise LocalCiError(f"Service {service_name} has no image")
        container_name = f"mjobs-local-ci-{self.spec.name}-{self.token}-{service_name}"
        args = [
            "run", "-d", "--name", container_name,
            "--hostname", service_name,
            "--restart", "no",
            "--cpus", "1", "--memory", "512m", "--pids-limit", "256",
            "--security-opt", "no-new-privileges",
            *_labels(self.spec.name, self.token, self.deadline),
        ]
        for key, value in (service.get("env") or {}).items():
            args.extend(["-e", f"{key}={render(value, self.context, self.state)}"])
        ports = service.get("ports") or []
        if isinstance(ports, str):
            ports = [ports]
        for mapping in ports:
            parts = str(mapping).split(":")
            if len(parts) == 2:
                args.extend(["-p", f"127.0.0.1:{parts[0]}:{parts[1]}"])
            elif len(parts) == 3 and parts[0] in {"127.0.0.1", "localhost"}:
                args.extend(["-p", f"127.0.0.1:{parts[1]}:{parts[2]}"])
            else:
                args.extend(["-p", str(mapping)])
        options_text = service.get("options")
        if options_text:
            args.extend(shlex.split(str(options_text)))
        args.append(image)
        return container_name, args

    def _dind_exec(self, *args: str) -> subprocess.CompletedProcess[str]:
        if not self.job_container:
            raise LocalCiError("Job container is not running for private-daemon services")
        return _docker(
            "exec", "-e", "DOCKER_HOST=tcp://127.0.0.1:2375",
            self.job_container, "docker", *args, timeout=120,
        )

    def start_services_in_dind(self) -> None:
        """Start workflow services inside the job's own private Docker daemon."""
        names: dict[str, str] = {}
        for service_name, service in self.services_config.items():
            if not isinstance(service, dict):
                continue
            _, args = self._service_run_args(service_name, service)
            created = self._dind_exec(*args)
            if created.returncode != 0:
                raise LocalCiError(
                    f"Could not start private-daemon service {service_name}: {created.stderr[-800:]}"
                )
            created_id = created.stdout.strip()
            if not created_id:
                raise LocalCiError(f"Private-daemon service {service_name} returned no container id")
            names[service_name] = created_id
        for service_name, created_id in names.items():
            self._wait_service_healthy_in_dind(service_name, created_id)

    def _wait_service_healthy_in_dind(self, name: str, container_id: str) -> None:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            status = self._dind_exec(
                "inspect", "--format",
                "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                container_id,
            )
            health = status.stdout.strip()
            if health == "healthy":
                return
            if health == "unhealthy":
                logs = self._dind_exec("logs", "--tail", "40", container_id)
                raise LocalCiError(f"Private-daemon service {name} became unhealthy:\n{logs.stdout[-1500:]}")
            if health in {"none", ""}:
                running = self._dind_exec("inspect", "--format", "{{.State.Running}}", container_id)
                if running.stdout.strip() == "true":
                    time.sleep(1)
                    if time.monotonic() + 3 >= deadline:
                        return
                    continue
            time.sleep(0.75)
        raise LocalCiError(f"Private-daemon service {name} did not become healthy within 180s")

    def _wait_service_healthy(self, name: str, container_id: str) -> None:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            status = _docker("inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}", container_id)
            health = status.stdout.strip()
            if health == "healthy":
                return
            if health == "none":
                running = _docker("inspect", "--format", "{{.State.Running}}", container_id).stdout.strip()
                if running == "true":
                    time.sleep(1)
                    if time.monotonic() + 3 >= deadline:
                        return
                    continue
            if health == "unhealthy":
                logs = _docker("logs", "--tail", "40", container_id)
                raise LocalCiError(f"Service {name} became unhealthy:\n{logs.stdout[-1500:]}")
            time.sleep(0.75)
        raise LocalCiError(f"Service {name} did not become healthy within 180s")

    def start_dind(self) -> None:
        self.network_name = f"mjobs-local-ci-{self.token}"
        created = _docker(
            "network", "create", "--driver", "bridge",
            "--label", "com.mjobs.local-ci.owner=local-ci",
            "--label", f"com.mjobs.local-ci.job={self.spec.name}",
            "--label", f"com.mjobs.local-ci.token={self.token}",
            "--label", f"com.mjobs.local-ci.expires={self.deadline}",
            self.network_name,
        )
        if created.returncode != 0:
            raise LocalCiError(f"Could not create private Docker network: {created.stderr[-800:]}")
        self.networks.append(self.network_name)
        self._arm_watchdog()
        self.dind_name = f"mjobs-local-ci-dind-{self.token}"
        result = _docker(
            "run", "-d", "--name", self.dind_name, "--hostname", "dind",
            "--privileged", "--network", self.network_name,
            "--restart", "no", "--cpus", self.options.dind_cpus,
            "--memory", self.options.dind_memory,
            "--env", "DOCKER_TLS_CERTDIR=",
            *_labels(self.spec.name, self.token, self.deadline),
            self.dind_image,
        )
        if result.returncode != 0:
            raise LocalCiError(f"Could not start private Docker-in-Docker daemon: {result.stderr[-800:]}")
        self.dind_container = result.stdout.strip()
        self.containers.append(self.dind_container)
        self._arm_watchdog()
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            probe = _docker("exec", self.dind_container, "docker", "info")
            if probe.returncode == 0:
                return
            # The dind image does not necessarily have a docker CLI; probe the API socket instead.
            probe = _docker("exec", self.dind_container, "sh", "-c", "nc -z 127.0.0.1 2375 || wget -q -O- http://127.0.0.1:2375/_ping")
            if probe.returncode == 0:
                return
            time.sleep(1)
        logs = _docker("logs", "--tail", "60", self.dind_container)
        raise LocalCiError(f"Private Docker-in-Docker daemon did not start:\n{logs.stdout[-1500:]}")

    def start_job_container(self) -> None:
        name = f"mjobs-local-ci-{self.spec.name}-{self.token}"
        args = [
            "create", "--name", name,
            "--restart", "no",
            "--cpus", self.options.cpus,
            "--memory", self.options.memory,
            "--pids-limit", "2048",
            *_labels(self.spec.name, self.token, self.deadline),
        ]
        if self.dind:
            # Share the private daemon's network namespace so docker-published test
            # ports (for example 127.0.0.1:18700) are reachable exactly as on a
            # host-run Docker daemon. The daemon itself is a private container;
            # the host Docker socket is never involved.
            args.extend(["--network", f"container:{self.dind_name}"])
        else:
            args.extend(["--network", "host"])
        args.extend(["--entrypoint", "tail", self.image, "-f", "/dev/null"])
        created = _docker(*args)
        if created.returncode != 0:
            raise LocalCiError(f"Could not create job container: {created.stderr[-800:]}")
        self.job_container = created.stdout.strip()
        self.containers.append(self.job_container)
        self._arm_watchdog()
        self.container = self.job_container
        started = _docker("start", self.job_container)
        if started.returncode != 0:
            raise LocalCiError(f"Could not start job container: {started.stderr[-800:]}")
        setup = _docker(
            "exec", "-u", "0", self.job_container, "bash", "-lc",
            "mkdir -p /github/workspace /var/run/local-ci/temp /tmp/mjobs-local-ci/temp && "
            "touch /var/run/local-ci/github_env /var/run/local-ci/github_output "
            "/var/run/local-ci/github_summary /var/run/local-ci/github_path && "
            "chown -R 1001:1001 /github /var/run/local-ci /tmp/mjobs-local-ci",
        )
        if setup.returncode != 0:
            raise LocalCiError(f"Could not initialize job container: {setup.stderr[-800:]}")
        copy = _run_capture(
            ["docker", "cp", f"{self.stage}{os.sep}.", f"{self.job_container}:/github/workspace"],
            timeout=300,
        )
        if copy.returncode != 0:
            raise LocalCiError(f"Could not copy staged worktree into container: {copy.stderr[-800:]}")
        chown = _docker("exec", "-u", "0", self.job_container, "chown", "-R", "1001:1001", "/github/workspace")
        if chown.returncode != 0:
            raise LocalCiError(f"Could not chown staged worktree: {chown.stderr[-800:]}")
        self.extra_env = {}
        if self.dind:
            self.extra_env["DOCKER_HOST"] = "tcp://127.0.0.1:2375"
        self.context["github"]["workspace"] = "/github/workspace"

    def _docker_exec_args(self, env: dict[str, str], workdir: str) -> list[str]:
        args = ["exec", "-i", "--user", "runner", "-w", workdir]
        for key, value in env.items():
            if key in {"PATH"}:
                continue
            args.extend(["-e", f"{key}={value}"])
        if env.get("PATH"):
            args.extend(["-e", f"PATH={env['PATH']}"])
        return args

    def _run_container_command(self, command: str) -> int:
        return self.run_step_script(command, {}, working_dir="/github/workspace")

    def run_step_script(self, script: str, env: dict[str, str], working_dir: str | None = None,
                        timeout: int | None = None) -> int:
        if not self.container:
            raise LocalCiError("Job container is not running")
        if timeout is None:
            timeout = self.current_timeout
        merged = self.effective_env({**self.extra_env, **env})
        workdir = "/github/workspace"
        if working_dir:
            if working_dir.startswith("/"):
                workdir = working_dir
            else:
                workdir = "/github/workspace/" + working_dir
        script_path = _temp_path("local-ci-step-", ".sh")
        try:
            script_path.write_text(
                "#!/usr/bin/env bash\nset -e\nset -o pipefail\n" + script + "\n",
                encoding="utf-8",
                newline="\n",
            )
            self._truncate_outputs()
            copy = _run_capture(["docker", "cp", str(script_path), f"{self.container}:/var/run/local-ci/step.sh"])
            if copy.returncode != 0:
                raise LocalCiError(f"Could not copy step script: {copy.stderr[-400:]}")
            _docker("exec", "-u", "0", self.container, "chmod", "755", "/var/run/local-ci/step.sh")
            command = [
                "docker", *self._docker_exec_args(merged, workdir),
                self.container, "bash", "/var/run/local-ci/step.sh",
            ]
            return_code, timed_out = _stream(command, self.log_path, timeout=timeout, echo=True)
            if timed_out:
                return 124
            return return_code
        finally:
            script_path.unlink(missing_ok=True)
            self.read_env_files()

    def _truncate_outputs(self) -> None:
        _docker("exec", "-u", "0", self.job_container, "bash", "-lc",
                ": > /var/run/local-ci/github_output; : > /var/run/local-ci/github_path")

    def truncate_output(self) -> None:
        self._truncate_outputs()

    def read_env_files(self) -> None:
        if not self.job_container:
            return
        env_text = _docker("exec", self.job_container, "cat", "/var/run/local-ci/github_env").stdout
        if env_text:
            self.merge_env_file(env_text.splitlines())
        path_text = _docker("exec", self.job_container, "cat", "/var/run/local-ci/github_path").stdout
        if path_text:
            for item in _parse_path_lines(path_text):
                if item not in self.path_prefix:
                    self.path_prefix.insert(0, item)
        _docker("exec", "-u", "0", self.job_container, "bash", "-lc",
                ": > /var/run/local-ci/github_env; : > /var/run/local-ci/github_path")

    def read_step_outputs(self) -> dict[str, str]:
        text = _docker("exec", self.job_container, "cat", "/var/run/local-ci/github_output").stdout
        return _parse_env_lines(text)

    def _run_build_push_action(self, step_name: str, with_data: dict) -> tuple[int, str, str]:
        file_path = render(with_data.get("file", "Dockerfile"), self.context, self.state)
        context_path = render(with_data.get("context", "."), self.context, self.state)
        tags = render(with_data.get("tags", ""), self.context, self.state).split()
        tag = tags[0] if tags else f"mjobs-local-ci:{self.token}"
        # Never publish, regardless of workflow inputs.
        command = (
            f"docker build --progress=plain -f {shlex.quote(file_path)} "
            f"-t {shlex.quote(tag)} {shlex.quote(context_path)}"
        )
        rc = self.run_step_script(command, {**self.extra_env}, timeout=None)
        self.report.notes.append(
            f"build-push-action {step_name}: ran local build-only `{command}` (push disabled)"
        )
        return (0 if rc == 0 else rc), ("ok" if rc == 0 else "failed"), f"built {tag} locally (never pushed)"

    def cleanup(self) -> list[str]:
        if self.watchdog is not None:
            try:
                self.watchdog.terminate()
            except OSError:
                pass
            self.watchdog = None
        return _remove_exact(self.containers, self.networks, self.token)

    def _arm_watchdog(self) -> None:
        """Register every newly created resource with the detached cleanup watchdog."""
        if self.watchdog is not None:
            try:
                self.watchdog.terminate()
            except OSError:
                pass
            self.watchdog = None
        self.watchdog = _start_watchdog(self.token, self.containers, self.networks, self.deadline)
        if self.watchdog is None and not self._watchdog_warned:
            self.report.notes.append("warning: detached cleanup watchdog could not be started")
            self._watchdog_warned = True


class _WindowsDirectContext(_DirectContext):
    def __init__(self, stage: Path, spec: JobSpec, options: argparse.Namespace,
                 report: RunReport, log_path: Path, head: str, branch: str, job: dict):
        super().__init__(stage, spec, options, report, log_path, head, branch, job, windows=True)
        self.pwsh_path = shutil.which("pwsh") or "pwsh"
        self._prepare_env_files()

    def _prepare_env_files(self) -> None:
        for name in ("github_env", "github_output", "github_summary", "github_path"):
            (self.env_dir / name).write_text("", encoding="utf-8")
        (self.env_dir / "temp").mkdir(parents=True, exist_ok=True)
        (self.env_dir / "localappdata").mkdir(parents=True, exist_ok=True)
        (self.env_dir / "appdata").mkdir(parents=True, exist_ok=True)

    def _truncate_outputs(self) -> None:
        (self.env_dir / "github_output").write_text("", encoding="utf-8")
        (self.env_dir / "github_path").write_text("", encoding="utf-8")

    def truncate_output(self) -> None:
        self._truncate_outputs()

    def read_env_files(self) -> None:
        env_path = self.env_dir / "github_env"
        if env_path.exists():
            self.merge_env_file(env_path.read_text("utf-8", errors="replace").splitlines())
            env_path.write_text("", encoding="utf-8")
        path_path = self.env_dir / "github_path"
        if path_path.exists():
            for item in _parse_path_lines(path_path.read_text("utf-8", errors="replace")):
                if item not in self.path_prefix:
                    self.path_prefix.insert(0, item)
            path_path.write_text("", encoding="utf-8")

    def read_step_outputs(self) -> dict[str, str]:
        path = self.env_dir / "github_output"
        return _parse_env_lines(path.read_text("utf-8", errors="replace")) if path.exists() else {}

    def run_step_script(self, script: str, env: dict[str, str], working_dir: str | None = None,
                        timeout: int | None = None) -> int:
        if timeout is None:
            timeout = self.current_timeout
        merged = self.effective_env(env)
        process_env = _windows_child_env(merged, dict(os.environ))
        cwd = self.stage / (working_dir or "")
        script_path = _temp_path("local-ci-step-", ".ps1")
        try:
            script_path.write_text(script, encoding="utf-8-sig")
            self._truncate_outputs()
            command = [
                self.pwsh_path, "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(script_path),
            ]
            rc, timed_out = _stream(command, self.log_path, cwd=cwd, env=process_env,
                                    timeout=timeout, echo=True)
            if timed_out:
                return 124
            return rc
        finally:
            script_path.unlink(missing_ok=True)
            self.read_env_files()

    def _run_container_command(self, command: str) -> int:
        return 0

    def _run_build_push_action(self, step_name: str, with_data: dict) -> tuple[int, str, str]:
        return 1, "failed", "Docker build step is not supported by the Windows host engine"

    def run_uses(self, step: dict, index: int, step_name: str) -> tuple[int, str, str]:
        uses = str(step.get("uses", ""))
        action = uses.split("@", 1)[0]
        with_data = step.get("with") or {}
        if action == "actions/checkout":
            repository = render(with_data.get("repository", ""), self.context, self.state).strip()
            if not repository:
                return 0, "skipped", "local staged worktree is already checked out at HEAD"
            ref = render(with_data.get("ref", ""), self.context, self.state).strip()
            relative_path = render(with_data.get("path", ""), self.context, self.state).strip()
            target = (self.stage / relative_path).resolve() if relative_path else self.stage
            if not target.is_relative_to(self.stage.resolve()):
                return 1, "failed", f"checkout path escapes workspace: {relative_path}"
            target.mkdir(parents=True, exist_ok=True)
            if not (target / ".git").exists():
                _run_capture(["git", "init", "--quiet", str(target)], timeout=60)
                _run_capture(["git", "-C", str(target), "remote", "add", "origin",
                              f"https://github.com/{repository}.git"], timeout=60)
            fetch = _run_capture(
                ["git", "-C", str(target), "fetch", "--quiet", "--depth", "1", "origin", ref or "HEAD"],
                timeout=300,
            )
            if fetch.returncode != 0:
                fetch = _run_capture(["git", "-C", str(target), "fetch", "--quiet", "origin"], timeout=300)
                if fetch.returncode != 0:
                    return 1, "failed", f"checkout fetch failed: {fetch.stderr[-400:]}"
                checkout = _run_capture(["git", "-C", str(target), "checkout", "--quiet", "--detach", ref or "FETCH_HEAD"], timeout=120)
            else:
                checkout = _run_capture(["git", "-C", str(target), "checkout", "--quiet", "--detach", "FETCH_HEAD"], timeout=120)
            if checkout.returncode != 0:
                return 1, "failed", f"checkout failed: {checkout.stderr[-400:]}"
            return 0, "ok", f"checked out {repository}@{ref or 'default'} into {relative_path}"
        if action == "actions/setup-node":
            version = _run_capture(["node", "--version"], timeout=30).stdout.strip()
            return 0, "ok", f"host node {version}"
        if action.startswith("actions/upload-") or action.startswith("actions/download-"):
            return 0, "skipped", "artifact service not reproduced locally"
        return super().run_uses(step, index, step_name)


def _execute_steps(ctx: _DirectContext, job: dict, report: RunReport) -> int:
    steps = job.get("steps") or []
    if not isinstance(steps, list):
        raise LocalCiError("Workflow job has no steps list")
    timeout_minutes = job.get("timeout-minutes")
    job_deadline: float | None = None
    if timeout_minutes not in (None, ""):
        try:
            job_deadline = time.monotonic() + float(timeout_minutes) * 60.0
        except (TypeError, ValueError) as exc:
            raise LocalCiError(f"Invalid job timeout-minutes: {timeout_minutes!r}") from exc
    job_failed = False
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        name = _step_label(step, index)
        kind = "uses" if step.get("uses") else "run"
        if not should_run(step, ctx.context, ctx.state):
            status = "SKIPPED"
            note = "condition false or previous step failed"
            report.skipped.append({"name": name, "kind": kind, "reason": note})
            report.steps.append(StepResult(name, kind, status, 0.0, note))
            print(f"[local-ci] SKIP {name}: {note}", flush=True)
            continue
        # Never supply a GitHub token or secrets to a locally executed step.
        if _step_needs_credentials(step, ctx.context, ctx.state):
            note = "step requires github.token or secrets; skipped by local engine"
            report.skipped.append({"name": name, "kind": kind, "reason": note})
            report.steps.append(StepResult(name, kind, "SKIPPED", 0.0, note))
            print(f"[local-ci] SKIP {name}: {note}", flush=True)
            continue
        remaining_timeout: float | None = None
        if job_deadline is not None:
            remaining_timeout = job_deadline - time.monotonic()
            if remaining_timeout <= 0:
                note = f"job timeout-minutes={timeout_minutes} exceeded"
                report.skipped.append({"name": name, "kind": kind, "reason": note})
                report.steps.append(StepResult(name, kind, "TIMEOUT", 0.0, note))
                report.notes.append(note)
                print(f"[local-ci] TIMEOUT {name}: {note}", flush=True)
                job_failed = True
                ctx.state.failed = True
                break
        step_timeout = step.get("timeout-minutes")
        if step_timeout not in (None, ""):
            try:
                step_limit = float(step_timeout) * 60.0
            except (TypeError, ValueError) as exc:
                raise LocalCiError(f"Invalid step timeout-minutes: {step_timeout!r}") from exc
            remaining_timeout = step_limit if remaining_timeout is None else min(remaining_timeout, step_limit)
        ctx.current_timeout = remaining_timeout
        print(f"[local-ci] RUN  {name}", flush=True)
        started = time.monotonic()
        ctx.render_step_env(step)
        ctx.truncate_output()
        status_word = "ok"
        note = ""
        if kind == "uses":
            rc, status_word, note = ctx.run_uses(step, index, name)
            if rc == 0 and status_word == "skipped":
                report.skipped.append({"name": name, "kind": kind, "reason": note})
                report.steps.append(StepResult(name, kind, "SKIPPED", time.monotonic() - started, note))
                report.notes.append(f"{name}: skipped - {note}")
                print(f"[local-ci] SKIP {name}: {note}", flush=True)
                ctx.current_timeout = None
                continue
        else:
            script = render(step.get("run", ""), ctx.context, ctx.state)
            working_dir = step.get("working-directory")
            working_dir = render(working_dir, ctx.context, ctx.state) if working_dir else None
            shell_name = str(step.get("shell", "bash")).strip()
            if not ctx.windows and shell_name not in {"bash", "sh"}:
                report.steps.append(StepResult(name, kind, "FAILED", 0.0, f"unsupported shell {shell_name}"))
                ctx.current_timeout = None
                job_failed = True
                ctx.state.failed = True
                continue
            rc = ctx.run_step_script(script, {}, working_dir=working_dir,
                                     timeout=ctx.current_timeout)
            status_word = "ok" if rc == 0 else "failed"
            if rc == 124:
                note = f"step timed out after {ctx.current_timeout:.1f}s" if ctx.current_timeout else "step timed out"
        ctx.current_timeout = None
        if rc == 0 and status_word != "failed":
            step_status = "PASS"
        elif rc == 124:
            step_status = "TIMEOUT"
            note = note or "timed out"
        else:
            step_status = "FAIL"
        _record_step(report, name, kind, started, step_status, note)
        if kind == "uses":
            ctx.report.notes.append(f"{name}: {status_word} - {note}")
        step_id = step.get("id")
        if step_id:
            outputs = ctx.read_step_outputs()
            ctx.context["steps"].setdefault(str(step_id), {})["outputs"] = outputs
            ctx.context["steps"][str(step_id)]["outcome"] = "success" if rc == 0 else "failure"
        if rc != 0:
            continue_on_error = step.get("continue-on-error", False)
            if isinstance(continue_on_error, str):
                continue_on_error = render(continue_on_error, ctx.context, ctx.state).lower() == "true"
            if not continue_on_error:
                job_failed = True
                ctx.state.failed = True
    return 1 if job_failed else 0


def _step_needs_credentials(step: dict, context: dict, state: _ExprState) -> bool:
    raw = [step.get("run", ""), step.get("env") or {}, step.get("with") or {}]
    text = json.dumps(_json_safe(raw), default=str)
    # Match GitHub expressions only: Python's stdlib `secrets.token_hex(6)` in
    # connected-acceptance.yml is not a GitHub secret reference.
    return bool(re.search(r"\$\{\{[^}]*\b(?:github\.token|secrets\.)", text))


def run_direct_engine(stage: Path, spec: JobSpec, options: argparse.Namespace,
                      report: RunReport, log_path: Path, head: str, branch: str) -> int:
    _, job = load_workflow_job(stage, spec)
    dind = spec.engine == "direct-dind"
    services = job.get("services") if isinstance(job.get("services"), dict) else None
    ctx = _DockerDirectContext(stage, spec, options, report, log_path, head, branch, job,
                               dind=dind, services=services)
    condition = job.get("if")
    if condition is not None and str(condition).strip() and not should_run(
        {"if": condition}, ctx.context, ctx.state
    ):
        note = f"job-level if condition false: {condition}"
        report.skipped.append({"name": f"job:{spec.job_id}", "kind": "job", "reason": note})
        report.steps.append(StepResult(f"job:{spec.job_id}", "job", "SKIPPED", 0.0, note))
        report.notes.append(note)
        report.result = "SKIPPED"
        report.exit_code = 0
        print(f"[local-ci] SKIP job {spec.job_id}: {note}", flush=True)
        return 0
    exit_code = 1
    cleanup_problems: list[str] = []
    try:
        if dind:
            ctx.start_dind()
            ctx.report.notes.append(
                f"private Docker-in-Docker daemon: {ctx.dind_image} (privileged, no host socket)"
            )
        elif services:
            ctx.start_services()
            ctx.report.notes.append(
                f"guarded service containers: {', '.join(sorted(services))} "
                "(loopback-only, one-hour lease, ownership labels)"
            )
        ctx.start_job_container()
        if dind and services:
            ctx.start_services_in_dind()
            ctx.report.notes.append(
                f"workflow services inside the private Docker daemon: {', '.join(sorted(services))} "
                "(temporary daemon is removed after the run; host Docker socket never passed)"
            )
        exit_code = _execute_steps(ctx, job, report)
    finally:
        if ctx.job_container and _docker_ok("inspect", ctx.job_container):
            destination = _artifact_dir(report, "direct")
            copied = _run_capture(
                ["docker", "cp", f"{ctx.job_container}:/github/workspace/outputs",
                 str(destination)],
                timeout=120,
            )
            if copied.returncode == 0:
                _collect_junit_counts(destination, report)
        cleanup_problems = ctx.cleanup()
        if cleanup_problems:
            print("MANUAL_REVIEW_REQUIRED " + "; ".join(cleanup_problems), file=sys.stderr)
            report.notes.append("cleanup problems: " + "; ".join(cleanup_problems))
            exit_code = 3
    return exit_code


def run_windows_engine(stage: Path, spec: JobSpec, options: argparse.Namespace,
                       report: RunReport, log_path: Path, head: str, branch: str) -> int:
    if os.name != "nt":
        raise LocalCiError("The fleet/Windows job runs directly on Windows; this host is not Windows.")
    _, job = load_workflow_job(stage, spec)
    ctx = _WindowsDirectContext(stage, spec, options, report, log_path, head, branch, job)
    condition = job.get("if")
    if condition is not None and str(condition).strip() and not should_run(
        {"if": condition}, ctx.context, ctx.state
    ):
        note = f"job-level if condition false: {condition}"
        report.skipped.append({"name": f"job:{spec.job_id}", "kind": "job", "reason": note})
        report.steps.append(StepResult(f"job:{spec.job_id}", "job", "SKIPPED", 0.0, note))
        report.notes.append(note)
        report.result = "SKIPPED"
        report.exit_code = 0
        print(f"[local-ci] SKIP job {spec.job_id}: {note}", flush=True)
        return 0
    node_result = _run_capture(["node", "--version"], timeout=30)
    if node_result.returncode == 0:
        version = node_result.stdout.strip()
        report.notes.append(f"host node version: {version}")
        if not version.startswith("v24."):
            report.notes.append(
                f"host Node is {version}, not the hosted windows-latest Node 24; recorded as a parity limitation"
            )
    ctx.report.notes.append("runs trusted code directly on Windows (no VM), per Stage 1 plan")
    return _execute_steps(ctx, job, report)


# ---------------------------------------------------------------------------
# Orchestration and CLI
# ---------------------------------------------------------------------------


def _print_jobs() -> None:
    print("Supported jobs:")
    for name in JOBS:
        spec = JOBS[name]
        shard = f" [--shard 0..{spec.shard_count - 1}]" if spec.supports_shard else ""
        print(f"  {name:<14}{shard:<20} {spec.description}")
        if spec.limitations:
            print(f"  {'':<14}{'':<20} note: {spec.limitations}")
    print("\nNot reproducible locally:")
    for name, reason in NOT_REPRODUCIBLE.items():
        print(f"  {name:<20} {reason}")


def _resolve_job(name: str) -> JobSpec:
    if name == "_watchdog":
        raise LocalCiError("internal command")
    key = name.lower()
    if key in NOT_REPRODUCIBLE:
        raise LocalCiError(f"{name} cannot be reproduced locally: {NOT_REPRODUCIBLE[key]}")
    if key not in ALIASES:
        raise LocalCiError(
            f"Unknown job {name!r}. Supported: {', '.join(JOBS)}. "
            "Run with --list to see all jobs and why some cannot run locally."
        )
    return JOBS[ALIASES[key]]


def _render_plan(stage: Path, spec: JobSpec, options: argparse.Namespace) -> None:
    _, job = load_workflow_job(stage, spec)
    print(f"job: {spec.name} ({spec.workflow} / {spec.job_id}) engine={options.engine or spec.engine}")
    if spec.supports_shard:
        print(f"shard: {options.shard}/{spec.shard_count}")
    print(f"image: {options.image}")
    print(f"runs-on: {job.get('runs-on')}")
    print(f"timeout-minutes: {job.get('timeout-minutes')}")
    for index, step in enumerate(job.get("steps") or []):
        print(f"  - {_step_label(step, index)}")


def _run_one(spec: JobSpec, options: argparse.Namespace) -> int:
    if spec.supports_shard and not (0 <= options.shard < spec.shard_count):
        raise LocalCiError(f"shard must be between 0 and {spec.shard_count - 1}")
    image_check = _docker("image", "inspect", options.image)
    if image_check.returncode != 0:
        raise LocalCiError(
            f"Runner image {options.image!r} is not present locally. "
            "Build it from ops/local-runners/image (PR #1975 owns it)."
        )
    if spec.engine == "direct-dind" and not _docker_ok("image", "inspect", options.dind_image):
        raise LocalCiError(f"Private Docker daemon image {options.dind_image!r} is not present locally.")

    os.environ["MJOBS_LOCAL_CI_LOCK_JOB"] = spec.name
    with job_lock(wait=options.wait):
        try:
            base = _git(ROOT, "rev-parse", "origin/main").strip()
        except LocalCiError:
            base = ""
        head = _git(ROOT, "rev-parse", "HEAD").strip()
        branch = _git(ROOT, "rev-parse", "--abbrev-ref", "HEAD").strip()
        report = RunReport(
            job=spec.name, workflow=spec.workflow, job_id=spec.job_id,
            engine=options.engine or spec.engine, head=head, branch=branch, base=base,
            image=options.image, started_at=_utc_now(),
        )
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        log_dir = ROOT / "outputs" / "local-ci"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{stamp}-{spec.name}.log"
        report.log_path = str(log_path)
        if options.report:
            report_path = Path(options.report)
        else:
            report_path = None

        if spec.heavy and not options.ignore_runner_load:
            total_runners, busy = small_runner_load(options.runner_cpu_threshold)
            if total_runners >= 5 and len(busy) >= total_runners:
                report.notes.append("all small runners busy: " + ", ".join(busy))
                print(f"[local-ci] REFUSE: all {total_runners} small runners are serving jobs: "
                      f"{', '.join(busy)}", file=sys.stderr)
                print("[local-ci] Wait for one to become idle, or pass --ignore-runner-load.", file=sys.stderr)
                report.result = "REFUSED"
                report.exit_code = 5
                report.finished_at = _utc_now()
                _write_report(report, report_path)
                return 5
            report.notes.append(
                f"small runners busy: {len(busy)}/{total_runners}"
                + (f" ({', '.join(busy)})" if busy else "")
            )
            print(
                f"[local-ci] small runners busy {len(busy)}/{total_runners} "
                f"(refuse only when all five are busy); "
                f"proceeding with one heavy job (job cpus={options.cpus}, dind cpus={options.dind_cpus})",
                flush=True,
            )

        stage = Path(tempfile.mkdtemp(prefix=f"mjobs-local-ci-{spec.name}-"))
        started = time.monotonic()
        exit_code = 1
        try:
            print(f"[local-ci] staging {head[:12]} on {branch}", flush=True)
            head_actual, branch_actual = stage_repo(ROOT, stage)
            report.head = head_actual
            report.branch = branch_actual
            if options.print_plan:
                _render_plan(stage, spec, options)
                report.result = "PLAN"
                report.finished_at = _utc_now()
                _write_report(report, report_path)
                return 0
            requested_engine = options.engine or ("auto" if spec.engine == "act" else spec.engine)
            if requested_engine == "windows" or spec.engine == "windows":
                report.engine = "windows"
                exit_code = run_windows_engine(stage, spec, options, report, log_path, head_actual, branch_actual)
            elif requested_engine in {"direct", "direct-dind"}:
                report.engine = requested_engine
                exit_code = run_direct_engine(stage, spec, options, report, log_path, head_actual, branch_actual)
            elif requested_engine == "act":
                report.engine = "act"
                exit_code, timed_out = run_act_engine(stage, spec, options, report, log_path)
                report.engine_attempts.append({"engine": "act", "exit_code": exit_code, "timed_out": timed_out})
            elif requested_engine == "auto":
                report.engine = "act"
                attempt_start = time.monotonic()
                exit_code, timed_out = run_act_engine(stage, spec, options, report, log_path)
                report.engine_attempts.append(
                    {"engine": "act", "exit_code": exit_code, "timed_out": timed_out,
                     "elapsed_seconds": round(time.monotonic() - attempt_start, 3)}
                )
                infra_failure = _act_looks_like_infrastructure_failure(log_path)
                if exit_code != 0 and (timed_out or infra_failure):
                    reason = "timeout" if timed_out else "act infrastructure failure"
                    print(f"[local-ci] act could not run this job ({reason}); falling back to direct engine", flush=True)
                    report.notes.append(f"act fallback to direct engine: {reason}")
                    report.skipped.append({"name": "act engine", "kind": "engine", "reason": reason})
                    # Remove output produced by act pass from log? Keep log appended for evidence.
                    report.engine = "direct"
                    exit_code = run_direct_engine(stage, spec, options, report, log_path, head_actual, branch_actual)
                    report.engine_attempts.append({"engine": "direct", "exit_code": exit_code})
            else:
                raise LocalCiError(f"Unsupported engine: {requested_engine}")
            if report.result != "SKIPPED":
                report.result = "PASS" if exit_code == 0 else "FAIL"
            report.exit_code = exit_code
            _extract_log_summaries(log_path, report)
        finally:
            report.finished_at = _utc_now()
            report.elapsed_seconds = time.monotonic() - started
            if options.keep_stage:
                report.notes.append(f"kept staged worktree: {stage}")
            else:
                shutil.rmtree(stage, ignore_errors=True)
        written = _write_report(report, report_path)
        print(
            f"[local-ci] {spec.name}: {report.result} ({report.elapsed_seconds:.1f}s) "
            f"engine={report.engine} head={report.head[:12]}",
            flush=True,
        )
        print(f"[local-ci] report: {written}", flush=True)
        print(f"[local-ci] log: {log_path}", flush=True)
        return exit_code


def _watchdog_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="local_ci _watchdog")
    parser.add_argument("token")
    parser.add_argument("containers")
    parser.add_argument("networks")
    parser.add_argument("deadline", type=float)
    args = parser.parse_args(argv)
    return _watchdog_cleanup(
        args.token,
        [item for item in args.containers.split(",") if item],
        [item for item in args.networks.split(",") if item],
        args.deadline,
    )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "_watchdog":
        return _watchdog_cli(argv[1:])
    parser = argparse.ArgumentParser(
        prog="python -m tools.dev.local_ci",
        description="Run MJobs GitHub Actions workflow jobs locally (Stage 1).",
    )
    parser.add_argument("job", nargs="?", help="job name (see --list)")
    parser.add_argument("--list", action="store_true", help="list supported and non-reproducible jobs")
    parser.add_argument("--engine", choices=("auto", "act", "direct", "direct-dind"), default=None,
                        help="override the default engine for this job")
    parser.add_argument("--shard", type=int, default=0, help="matrix shard index (default 0)")
    parser.add_argument("--event-ref", default="",
                        help="simulated workflow_dispatch git ref for github.ref (default refs/heads/<current branch>)")
    parser.add_argument("--image", default=os.environ.get("MJOBS_LOCAL_CI_IMAGE", DEFAULT_IMAGE),
                        help=f"runner image (default {DEFAULT_IMAGE})")
    parser.add_argument("--dind-image", default=os.environ.get("MJOBS_LOCAL_CI_DIND_IMAGE", DIND_IMAGE),
                        help=f"private Docker daemon image (default {DIND_IMAGE})")
    parser.add_argument("--act-path", default=None, help="path to act executable")
    parser.add_argument("--act-timeout", type=int, default=3600,
                        help="seconds before act is considered unable to run the job (default 3600)")
    parser.add_argument("--cpus", default="2", help="CPU limit for the direct job container (default 2)")
    parser.add_argument("--memory", default="4g", help="memory limit for the direct job container (default 4g)")
    parser.add_argument("--dind-cpus", default="2", help="CPU limit for the private Docker daemon (default 2)")
    parser.add_argument("--dind-memory", default="4g", help="memory limit for the private Docker daemon (default 4g)")
    parser.add_argument("--runner-cpu-threshold", type=float, default=10.0,
                        help="CPU percent that marks a small runner busy (default 10)")
    parser.add_argument("--ignore-runner-load", action="store_true",
                        help="skip the busy-small-runner check (use only when runners are idle)")
    parser.add_argument("--wait", action="store_true", help="wait for the one-heavy-job lock")
    parser.add_argument("--keep-stage", action="store_true", help="keep the staged worktree for inspection")
    parser.add_argument("--print-plan", action="store_true", help="stage and print the job plan without running")
    parser.add_argument("--report", default=None, help="write JSON report to this path")
    args = parser.parse_args(argv)
    if args.list or not args.job:
        _print_jobs()
        return 0 if args.list else 2
    try:
        spec = _resolve_job(args.job)
        return _run_one(spec, args)
    except LocalCiError as exc:
        print(f"local-ci: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
