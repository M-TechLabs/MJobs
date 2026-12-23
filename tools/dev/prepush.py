"""Fast local pre-push validation for MJobs.

One command mirrors the fast CI gates that can run locally: whitespace/diff
check, repository policy, a scoped secret scan (working tree plus branch diff,
never a full-history scan), scoped Python unit tests and scoped web checks.
Exit status is the verdict. Secret findings never print matched text.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = "origin/main"
DEFAULT_BUDGET_SECONDS = 900
OUTPUT_TAIL_CHARS = 4000
MAX_FINDINGS_PRINTED = 20

COMPOSE_FILE = "compose.yml"
POSTGRES_IMAGE_REF = "postgres:17"
# Reviewed local image digests; never pull or build images during prepush.
POSTGRES_IMAGE_ID = "sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f"
REDIS_IMAGE_REF = "redis:7"
REDIS_IMAGE_ID = "sha256:c6eabf748fc7a61dbb5a705c78bcf3d6377b1127a97d0ce965c11c44ba46896f"
POSTGRES_USER = "mjobs"
POSTGRES_DATABASE = "mjobs_test"
POSTGRES_MEMORY = "512m"
POSTGRES_CPUS = "1"
POSTGRES_PIDS_LIMIT = "256"
REDIS_MEMORY = "256m"
REDIS_CPUS = "0.5"
REDIS_PIDS_LIMIT = "128"
FIXTURE_TTL_SECONDS = 3600
DEFAULT_INTEGRATION_TIMEOUT_SECONDS = 600
MAX_INTEGRATION_TIMEOUT_SECONDS = 3600
FIXTURE_PATTERN = re.compile(r"mjobs-prepush-[0-9a-f]{12}\Z")
FIXTURE_TOKEN_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
FIXTURE_TOKEN_LABEL = "com.mjobs.dev.prepush"
FIXTURE_EXPIRY_LABEL = "com.mjobs.dev.prepush.expires"
FIXTURE_PROJECT_LABEL = "com.mjobs.dev.prepush.project"
FIXTURE_SERVICE_LABEL = "com.mjobs.dev.prepush.service"
FIXTURE_RESERVED_PROJECTS = frozenset({"mjobs-micro", "mjobs", "mjobs-personal"})
FIXTURE_REAP_TOKEN_ENV = "MJOBS_PREPUSH_REAP_TOKEN"
DOCKER_PREFLIGHT_TIMEOUT_SECONDS = 30
DOCKER_OPERATION_TIMEOUT_SECONDS = 120
POSTGRES_READY_TIMEOUT_SECONDS = 90
REDIS_READY_TIMEOUT_SECONDS = 60
RESERVED_HOST_PORTS = frozenset({18700, 18701, 18801})
FIXTURE_EXTRA_DATABASES = (
    "mjobs_worker_recovery",
    "mjobs_test_application_crash",
    "mjobs_test_backup_credentials",
    "mjobs_test_durable_extraction",
    "mjobs_priority_validation",
    "mjobs_retry_validation",
)
CORE_INTEGRATION_TARGETS = (
    "tests/integration/test_operation_concurrency_postgres.py",
    "tests/integration/test_application_state_machine_postgres.py",
    "tests/integration/test_durable_ai_dispatch.py",
    "tests/integration/test_fleet_t11_rq_recovery.py::FleetT11RqRecoveryTests",
)
MAX_INTEGRATION_TARGETS = 50
DOCKER_CLIENT_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "PROGRAMDATA", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
})
CHILD_ENV_KEYS = DOCKER_CLIENT_ENV_KEYS | frozenset({
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
})
DOCKER_CONNECTION_ENV_KEYS = frozenset({
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH", "DOCKER_CONFIG",
})


class PrepushError(RuntimeError):
    """A deterministic pre-push setup or input error."""


class FixtureError(PrepushError):
    """A disposable Docker fixture setup, validation or cleanup failure."""


class ManualReviewRequired(PrepushError):
    """Cleanup could not be proven; an operator must inspect exact resources."""


def _pattern(regex: str) -> re.Pattern[str]:
    return re.compile(regex)


# Curated high-confidence token shapes only. Regex definitions are not literal
# tokens, so scanning this file never matches itself.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-key", _pattern(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("aws-access-key-id", _pattern(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", _pattern(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b")),
    ("github-fine-grained-token", _pattern(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("slack-token", _pattern(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("api-key", _pattern(r"\bsk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}\b")),
    ("google-api-key", _pattern(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("gitlab-token", _pattern(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("npm-token", _pattern(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("stripe-secret-key", _pattern(r"\bsk_live_[A-Za-z0-9]{20,}\b")),
)


def redact(text: str) -> str:
    """Replace high-confidence secret shapes before printing command output."""
    for _, pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def redact_values(text: str, values: Sequence[str]) -> str:
    """Replace generated fixture credentials/URLs and token shapes."""
    for value in sorted({value for value in values if value}, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    return redact(text)


def _run_git(root: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def resolve_commit(root: Path, revision: str) -> str:
    result = _run_git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    commit = result.stdout.strip()
    if result.returncode != 0 or not commit:
        raise PrepushError(f"base ref '{revision}' is unavailable; fetch it or pass --base")
    return commit


def collect_changed_paths(root: Path, base: str = DEFAULT_BASE) -> list[str]:
    """Collect committed, staged, unstaged and untracked paths vs base."""
    root = root.resolve()
    resolve_commit(root, base)
    paths: set[str] = set()
    commands = (
        ("diff", "--name-only", "-z", f"{base}...HEAD"),
        ("diff", "--name-only", "-z"),
        ("diff", "--name-only", "--cached", "-z"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    )
    for args in commands:
        result = _run_git(root, *args)
        if result.returncode != 0:
            detail = result.stderr.strip()[:200] or "unknown git error"
            raise PrepushError(f"git {' '.join(args)} failed: {detail}")
        for raw in result.stdout.split("\0"):
            path = raw.replace("\\", "/")
            if path:
                paths.add(path)
    return sorted(paths)


def _scan_text(
    text: str,
    path: str,
    *,
    line_offset: int = 0,
    source: str,
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for number, line in enumerate(text.splitlines(), 1):
        for rule, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append({
                    "path": path,
                    "line": number + line_offset,
                    "rule": rule,
                    "source": source,
                })
    return findings


_GIT_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
    "e": b"\x1b",
}


def _read_git_quoted(text: str) -> tuple[str | None, str]:
    if not text.startswith('"'):
        return None, text
    index = 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return text[: index + 1], text[index + 1 :]
        index += 1
    return None, text


def _unquote_git_path(token: str) -> str:
    """Decode git C-style quoted paths (octal escapes encode UTF-8 bytes)."""
    if len(token) < 2 or not (token.startswith('"') and token.endswith('"')):
        return token
    inner = token[1:-1]
    decoded = bytearray()
    index = 0
    while index < len(inner):
        char = inner[index]
        if char != "\\":
            decoded.extend(char.encode("utf-8"))
            index += 1
            continue
        index += 1
        if index >= len(inner):
            return token
        escape = inner[index]
        index += 1
        if escape in "01234567":
            digits = escape
            while len(digits) < 3 and index < len(inner) and inner[index] in "01234567":
                digits += inner[index]
                index += 1
            decoded.append(int(digits, 8) & 0xFF)
            continue
        replacement = _GIT_ESCAPES.get(escape)
        if replacement is None:
            return token
        decoded.extend(replacement)
    return decoded.decode("utf-8", errors="replace")


def _strip_diff_prefix(path: str) -> str:
    if path.startswith(("a/", "b/")):
        return path[2:]
    return path


def _parse_diff_header_paths(rest: str) -> tuple[str | None, str | None]:
    """Parse old/new paths after ``diff --git `` into unquoted repo-relative paths."""
    rest = rest.rstrip("\r")
    if not rest:
        return None, None
    old_token: str | None = None
    new_token: str | None = None
    if rest.startswith('"'):
        old_token, remainder = _read_git_quoted(rest)
        if old_token is None or not remainder.startswith(" "):
            return None, None
        remainder = remainder[1:]
        if remainder.startswith('"'):
            new_token, _tail = _read_git_quoted(remainder)
            if new_token is None:
                return None, None
        else:
            new_token = remainder
    else:
        candidates: list[int] = []
        position = rest.find(" b/")
        while position != -1:
            candidates.append(position)
            position = rest.find(" b/", position + 1)
        if not candidates:
            return None, None
        chosen = candidates[0]
        if rest.startswith("a/"):
            for position in candidates:
                if rest[2:position] == rest[position + 3 :]:
                    chosen = position
                    break
        old_token = rest[:chosen]
        new_token = rest[chosen + 1 :]
    old_path = _strip_diff_prefix(_unquote_git_path(old_token)) if old_token else None
    new_path = _strip_diff_prefix(_unquote_git_path(new_token)) if new_token else None
    return (old_path or None, new_path or None)


def _parse_diff_path(value: str) -> str | None:
    value = value.rstrip("\r")
    if value.startswith('"'):
        token, _tail = _read_git_quoted(value)
        value = _unquote_git_path(token if token is not None else value)
    elif value.endswith("\t"):
        value = value[:-1]
    if not value or value == "/dev/null":
        return None
    return _strip_diff_prefix(value)


def _parse_metadata_path(value: str) -> str:
    value = value.rstrip("\r")
    if value.startswith('"'):
        token, _tail = _read_git_quoted(value)
        if token is not None:
            return _unquote_git_path(token)
    elif value.endswith("\t"):
        value = value[:-1]
    return value


def _scan_branch_diff(root: Path, base: str) -> tuple[list[dict[str, object]], int]:
    """Scan only lines added by the branch relative to base."""
    result = _run_git(
        root,
        "diff",
        "--unified=0",
        "--no-color",
        "--no-ext-diff",
        f"{base}...HEAD",
        "--",
        timeout=120,
    )
    if result.returncode != 0:
        detail = result.stderr.strip()[:200] or "unknown git error"
        raise PrepushError(f"git diff for secret scan failed: {detail}")
    findings: list[dict[str, object]] = []
    current_path: str | None = None
    current_line = 0
    added_lines = 0
    in_hunk = False
    hunk = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for raw in result.stdout.splitlines():
        if raw.startswith("diff --git "):
            in_hunk = False
            header = raw[len("diff --git ") :]
            old_path, new_path = _parse_diff_header_paths(header)
            current_path = new_path or old_path
            continue
        if not in_hunk:
            if raw.startswith("rename to ") or raw.startswith("copy to "):
                current_path = _parse_metadata_path(raw.split(" ", 2)[2])
                continue
            if raw.startswith("rename from ") or raw.startswith("copy from "):
                parsed = _parse_metadata_path(raw.split(" ", 2)[2])
                if current_path is None:
                    current_path = parsed
                continue
            if raw.startswith("+++ "):
                current_path = _parse_diff_path(raw[4:])
                continue
            if raw.startswith("--- "):
                parsed = _parse_diff_path(raw[4:])
                if parsed is not None:
                    current_path = parsed
                continue
            match = hunk.match(raw)
            if match:
                in_hunk = True
                current_line = int(match.group(1))
                continue
            continue
        match = hunk.match(raw)
        if match:
            current_line = int(match.group(1))
            continue
        if raw.startswith("+"):
            added_lines += 1
            if current_path:
                line = raw[1:]
                for rule, pattern in SECRET_PATTERNS:
                    if pattern.search(line):
                        findings.append({
                            "path": current_path,
                            "line": current_line,
                            "rule": rule,
                            "source": "branch-diff",
                        })
            current_line += 1
        elif raw.startswith(" "):
            current_line += 1
    return findings, added_lines


def _scan_working_tree(root: Path) -> tuple[list[dict[str, object]], int]:
    """Scan tracked and untracked non-ignored working-tree files."""
    listing = _run_git(
        root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", timeout=60
    )
    if listing.returncode != 0:
        raise PrepushError("git ls-files failed while collecting working-tree files")
    findings: list[dict[str, object]] = []
    scanned = 0
    seen: set[str] = set()
    for raw in listing.stdout.split("\0"):
        relative = raw
        if not relative or relative in seen:
            continue
        seen.add(relative)
        candidate = root / relative
        try:
            if not candidate.is_file() or candidate.is_symlink():
                continue
            data = candidate.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        scanned += 1
        text = data.decode("utf-8", errors="replace")
        findings.extend(_scan_text(text, relative.replace("\\", "/"), source="working-tree"))
    return findings, scanned


def scan_secrets(root: Path, base: str = DEFAULT_BASE) -> dict[str, object]:
    """Run the local working-tree and branch-diff secret scan."""
    root = root.resolve()
    resolve_commit(root, base)
    branch_findings, added_lines = _scan_branch_diff(root, base)
    tree_findings, scanned_files = _scan_working_tree(root)
    findings = branch_findings + tree_findings
    unique: list[dict[str, object]] = []
    seen: set[tuple[object, ...]] = set()
    for finding in findings:
        key = (finding["path"], finding["line"], finding["rule"], finding["source"])
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return {
        "findings": unique,
        "scanned_files": scanned_files,
        "branch_diff_lines": added_lines,
    }


def format_findings(findings: Sequence[dict[str, object]]) -> str:
    """Render only path, line and rule; never the matched content."""
    lines = [
        f"  {finding['path']}:{finding['line']} rule={finding['rule']} source={finding['source']}"
        for finding in findings[:MAX_FINDINGS_PRINTED]
    ]
    remaining = len(findings) - MAX_FINDINGS_PRINTED
    if remaining > 0:
        lines.append(f"  ... and {remaining} more finding(s)")
    return "\n".join(lines)


def _resolve_argv(argv: Sequence[str]) -> list[str]:
    if not argv:
        return []
    executable = shutil.which(argv[0])
    return [executable or argv[0], *argv[1:]]


def default_runner(
    argv: Sequence[str],
    cwd: Path,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _resolve_argv(argv),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def display_command(argv: Sequence[str]) -> str:
    shown = list(argv)
    if shown and shown[0] == sys.executable:
        shown[0] = "python"
    return " ".join(shown)


BROAD_PREFIXES = (
    "planning/",
    ".github/workflows/",
    "apps/api/",
    "services/",
    "packages/",
    "db/",
    "models/",
)
BROAD_FILES = {"pyproject.toml", "requirements.txt", "requirements.lock"}


def select_python_targets(
    root: Path,
    changed_paths: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Choose focused unit tests, or report why a broad run is required."""
    root = root.resolve()
    targets: set[str] = set()
    broad: list[str] = []
    for raw in changed_paths:
        path = raw.replace("\\", "/")
        if path.startswith("tests/unit/") and path.endswith(".py"):
            if (root / path).is_file():
                targets.add(path)
            continue
        if path.startswith("tests/") and path.endswith(".py"):
            continue
        if path in BROAD_FILES or path.startswith(BROAD_PREFIXES):
            broad.append(path)
            continue
        if not path.endswith(".py"):
            continue
        if path.startswith(("tools/", "services/", "apps/", "cli/", "packages/")):
            stem = Path(path).stem
            candidates = (
                f"tests/unit/test_{stem}.py",
                f"tests/unit/test_dev_{stem}.py",
            )
            found = [candidate for candidate in candidates if (root / candidate).is_file()]
            if found:
                targets.update(found)
            else:
                broad.append(f"{path} (no scoped unit test)")
    return sorted(targets), sorted(set(broad))


def _npm_argv() -> list[str]:
    return ["npm"]


def select_web_commands(
    root: Path,
    changed_paths: Sequence[str],
) -> tuple[list[list[str]], str]:
    root = root.resolve()
    if not (root / "apps/web/package.json").is_file():
        return [], "apps/web package unavailable"
    web_changed = [p for p in changed_paths if p.startswith("apps/web/")]
    review_test_changed = "tests/ci/verified_review.test.cjs" in changed_paths
    if not web_changed and not review_test_changed:
        return [], "no changed web files"
    commands: list[list[str]] = []
    js_paths = [
        p for p in web_changed
        if p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))
        or p in {"apps/web/package.json", "apps/web/package-lock.json"}
    ]
    if js_paths:
        commands.append([*_npm_argv(), "run", "lint", "--prefix", "apps/web"])
        commands.append([*_npm_argv(), "run", "typecheck", "--prefix", "apps/web"])
    if review_test_changed:
        commands.append(["node", "--test", "tests/ci/verified_review.test.cjs"])
    web_root = root / "apps/web"
    targets: set[str] = set()
    for path in web_changed:
        if not path.startswith("apps/web/src/"):
            continue
        if path.endswith((".test.ts", ".test.tsx")):
            targets.add(path.removeprefix("apps/web/"))
        elif path.endswith((".ts", ".tsx", ".js", ".jsx")):
            suffix = "".join(Path(path).suffixes)
            stem = path[: -len(suffix)] if suffix else path
            for extension in (".test.tsx", ".test.ts", ".test.jsx", ".test.js"):
                candidate = root / f"{stem}{extension}"
                if candidate.is_file():
                    targets.add(candidate.relative_to(web_root).as_posix())
    if targets:
        commands.append([*_npm_argv(), "test", "--prefix", "apps/web", "--", *sorted(targets)])
    elif any(path.startswith("apps/web/src/") for path in js_paths):
        commands.append([*_npm_argv(), "test", "--prefix", "apps/web"])
    return commands, ""


def compose_service_images(root: Path) -> dict[str, str]:
    """Read the reviewed postgres/redis image pins from compose.yml."""
    path = Path(root) / COMPOSE_FILE
    try:
        text = path.read_text("utf-8")
    except OSError:
        raise FixtureError(f"{COMPOSE_FILE} is unavailable") from None
    images: dict[str, str] = {}
    in_services = False
    current_service: str | None = None
    service_indent = 0
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            current_service = None
            continue
        if not in_services:
            continue
        if current_service is None or indent <= service_indent:
            if stripped.endswith(":"):
                current_service = stripped[:-1].strip().strip("\"'")
                service_indent = indent
            else:
                current_service = None
            continue
        if current_service not in {"postgres", "redis"} or not stripped.startswith("image:"):
            continue
        value = stripped.split(":", 1)[1].strip()
        if value.startswith(("\"", "'")):
            quote = value[0]
            value = value[1:]
            end = value.find(quote)
            if end == -1:
                raise FixtureError(f"{COMPOSE_FILE} has a malformed image pin for {current_service}")
            value = value[:end].strip()
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        if value:
            images[current_service] = value
    for service in ("postgres", "redis"):
        if service not in images:
            raise FixtureError(f"{COMPOSE_FILE} has no pinned image for {service}")
    return images


def validate_compose_image_pins(root: Path) -> None:
    """Refuse to start a fixture when compose pins differ from reviewed images."""
    images = compose_service_images(root)
    expected = {"postgres": POSTGRES_IMAGE_REF, "redis": REDIS_IMAGE_REF}
    if images != expected:
        raise FixtureError(
            f"{COMPOSE_FILE} image pins {images} differ from reviewed fixture images {expected}"
        )


def validate_fixture_project(project: str) -> str:
    """Allow only fresh disposable prepush project identities."""
    if (
        not isinstance(project, str)
        or project in FIXTURE_RESERVED_PROJECTS
        or not FIXTURE_PATTERN.fullmatch(project)
    ):
        raise FixtureError(
            "Refusing non-allowlisted prepush fixture project; "
            "expected mjobs-prepush-<12 lowercase hex>"
        )
    return project


def validate_fixture_identity(project: str, token: str, expiry: int) -> None:
    validate_fixture_project(project)
    if not isinstance(token, str) or not FIXTURE_TOKEN_PATTERN.fullmatch(token):
        raise FixtureError("Refusing prepush fixture with invalid ownership token")
    if not re.fullmatch(r"[0-9]{1,12}", str(expiry)):
        raise FixtureError("Refusing prepush fixture with invalid expiry")


def fixture_network_name(project: str) -> str:
    validate_fixture_project(project)
    return f"{project}-net"


def fixture_container_name(project: str, service: str) -> str:
    validate_fixture_project(project)
    if service not in {"postgres", "redis"}:
        raise FixtureError("Unknown prepush fixture service")
    return f"{project}-{service}"


def _fixture_labels(project: str, token: str, expiry: int, service: str) -> list[str]:
    return [
        "--label", f"{FIXTURE_TOKEN_LABEL}={token}",
        "--label", f"{FIXTURE_EXPIRY_LABEL}={expiry}",
        "--label", f"{FIXTURE_PROJECT_LABEL}={project}",
        "--label", f"{FIXTURE_SERVICE_LABEL}={service}",
    ]


def build_network_create_args(project: str, token: str, expiry: int) -> list[str]:
    validate_fixture_identity(project, token, expiry)
    return [
        "docker", "network", "create", "--driver", "bridge",
        *_fixture_labels(project, token, expiry, "network"),
        fixture_network_name(project),
    ]


def _validate_image_id(image_id: str) -> str:
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise FixtureError("Refusing prepush fixture with an unpinned image identity")
    return image_id


def _validate_network_id(network_id: str) -> str:
    if not isinstance(network_id, str) or not re.fullmatch(r"[0-9a-f]{64}", network_id):
        raise FixtureError("Refusing prepush fixture with an invalid network identity")
    return network_id


def build_postgres_create_args(
    project: str,
    token: str,
    expiry: int,
    image_id: str,
    network_id: str,
) -> list[str]:
    validate_fixture_identity(project, token, expiry)
    _validate_image_id(image_id)
    _validate_network_id(network_id)
    return [
        "docker", "create", "--name", fixture_container_name(project, "postgres"),
        "--pull", "never", "--restart", "no",
        "--network", network_id,
        *_fixture_labels(project, token, expiry, "postgres"),
        "--memory", POSTGRES_MEMORY, "--memory-swap", POSTGRES_MEMORY,
        "--cpus", POSTGRES_CPUS, "--pids-limit", POSTGRES_PIDS_LIMIT,
        "--security-opt", "no-new-privileges",
        "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
        "--tmpfs", "/var/run/postgresql:rw,size=16m",
        "-e", "POSTGRES_PASSWORD",
        "-e", f"POSTGRES_USER={POSTGRES_USER}",
        "-e", f"POSTGRES_DB={POSTGRES_DATABASE}",
        "--publish", "127.0.0.1::5432",
        image_id,
    ]


def build_redis_create_args(
    project: str,
    token: str,
    expiry: int,
    image_id: str,
    network_id: str,
) -> list[str]:
    validate_fixture_identity(project, token, expiry)
    _validate_image_id(image_id)
    _validate_network_id(network_id)
    return [
        "docker", "create", "--name", fixture_container_name(project, "redis"),
        "--pull", "never", "--restart", "no",
        "--network", network_id,
        *_fixture_labels(project, token, expiry, "redis"),
        "--memory", REDIS_MEMORY, "--memory-swap", REDIS_MEMORY,
        "--cpus", REDIS_CPUS, "--pids-limit", REDIS_PIDS_LIMIT,
        "--security-opt", "no-new-privileges",
        "--tmpfs", "/data:rw,size=128m",
        "--publish", "127.0.0.1::6379",
        image_id,
        # Repository integration tests reject credentials in Redis URLs, so the
        # fixture is passwordless; it is isolated on a unique bridge network and
        # published only on 127.0.0.1 for the short fixture lifetime.
        "sh", "-c",
        'exec redis-server --save "" --appendonly no --protected-mode no',
    ]


def docker_client_environment(
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Minimal Docker client env; only connection allowlist, never credentials."""
    source = os.environ if source is None else source
    allowed = DOCKER_CLIENT_ENV_KEYS | DOCKER_CONNECTION_ENV_KEYS
    return {key: source[key] for key in allowed if key in source}


def integration_child_environment(
    source: Mapping[str, str],
    *,
    password: str,
    postgres_port: int,
    redis_port: int,
) -> dict[str, str]:
    """Sanitized test environment pointing only at the disposable fixture."""
    env = {key: source[key] for key in CHILD_ENV_KEYS if key in source}
    # Keep the unresolved path so POSIX virtualenv symlinks (.venv/bin/python)
    # prepend the venv bin directory (including console entry points), not /usr/bin.
    interpreter_dir = str(Path(os.path.abspath(sys.executable)).parent)
    existing_path = env.get("PATH", "")
    env["PATH"] = interpreter_dir + (os.pathsep + existing_path if existing_path else "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    def database_url(name: str) -> str:
        return (
            f"postgresql+psycopg://{POSTGRES_USER}:{password}"
            f"@127.0.0.1:{postgres_port}/{name}"
        )

    def redis_url(database: int) -> str:
        return f"redis://127.0.0.1:{redis_port}/{database}"

    env.update({
        "MJOBS_TEST_POSTGRES_URL": database_url("mjobs_test"),
        "MJOBS_WORKER_RECOVERY_POSTGRES_URL": database_url("mjobs_worker_recovery"),
        "MJOBS_APPLICATION_CRASH_POSTGRES_URL": database_url("mjobs_test_application_crash"),
        "MJOBS_SHARED_ADMISSION_POSTGRES_URL": database_url("mjobs_test"),
        "MJOBS_57_DISPOSABLE_POSTGRES_URL": database_url("mjobs_test"),
        "MJOBS_REDIS_URL": redis_url(0),
        "MJOBS_T11_REDIS_URL": redis_url(14),
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_DURABLE_COMPARISON_POSTGRES_URL": database_url("mjobs_test"),
        "MJOBS_BACKUP_CREDENTIAL_TEST_POSTGRES_URL": database_url("mjobs_test_backup_credentials"),
        "MJOBS_DURABLE_EXTRACTION_POSTGRES_URL": database_url("mjobs_test_durable_extraction"),
        "MJOBS_AI_EVALUATION_POSTGRES_URL": database_url("mjobs_test_durable_extraction"),
        "MJOBS_REVIEWED_IDENTITY_POSTGRES_URL": database_url("mjobs_test_durable_extraction"),
        "MJOBS_AI_REDIS_TEST_URL": redis_url(15),
        "MJOBS_PRIORITY_POSTGRES_URL": database_url("mjobs_priority_validation"),
        "MJOBS_PRIORITY_REDIS_URL": redis_url(15),
        "MJOBS_RETRY_POSTGRES_URL": database_url("mjobs_retry_validation"),
        "PGPASSWORD": password,
    })
    return env


_TARGET_NODE_PATTERN = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(\[[A-Za-z0-9_,.-]+\])?"
    r"(::[A-Za-z_][A-Za-z0-9_]*(\[[A-Za-z0-9_,.-]+\])?)*\Z"
)


def resolve_integration_targets(
    root: Path,
    extra_targets: Sequence[str] | None = None,
) -> list[str]:
    """Return the deterministic core targets plus validated extra integration targets."""
    root = Path(root).resolve()
    targets: list[str] = []
    for core in CORE_INTEGRATION_TARGETS:
        file_part = core.split("::", 1)[0]
        if not (root / file_part).is_file():
            raise PrepushError(f"core integration target is missing: {file_part}")
        targets.append(core)
    extras = list(extra_targets or ())
    if len(targets) + len(extras) > MAX_INTEGRATION_TARGETS:
        raise PrepushError(f"too many integration targets (maximum {MAX_INTEGRATION_TARGETS})")
    integration_root = (root / "tests/integration").resolve()
    for raw in extras:
        if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\n", "\r", "\x00")):
            raise PrepushError("integration target must be a single allowlisted tests/integration path")
        file_part, separator, node = raw.partition("::")
        if "\\" in file_part or file_part.startswith("/") or ".." in Path(file_part).parts:
            raise PrepushError(f"integration target escapes tests/integration: {raw}")
        if not (file_part.startswith("tests/integration/test_") and file_part.endswith(".py")):
            raise PrepushError(
                f"integration target must match tests/integration/test_*.py: {raw}"
            )
        candidate = (root / file_part).resolve()
        if not candidate.is_relative_to(integration_root) or not candidate.is_file():
            raise PrepushError(f"integration target file is unavailable: {file_part}")
        if separator and not _TARGET_NODE_PATTERN.fullmatch(node):
            raise PrepushError(f"integration target node selector is invalid: {raw}")
        normalized = (
            f"{Path(file_part).as_posix()}{separator}{node}"
            if separator else Path(file_part).as_posix()
        )
        if normalized not in targets:
            targets.append(normalized)
    return targets


DockerRunner = Callable[
    [Sequence[str], float, Mapping[str, str] | None],
    subprocess.CompletedProcess[str],
]
EnvCommandRunner = Callable[
    [Sequence[str], Path, float, Mapping[str, str] | None],
    subprocess.CompletedProcess[str],
]


def default_docker_runner(
    argv: Sequence[str],
    timeout: float,
    env: Mapping[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=None if env is None else dict(env),
        check=False,
    )


def default_integration_command_runner(
    argv: Sequence[str],
    cwd: Path,
    timeout: float,
    env: Mapping[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=dict(env) if env is not None else None,
        check=False,
    )


def _docker_action(argv: Sequence[str]) -> str:
    if len(argv) > 2 and argv[1] == "network":
        return f"network {argv[2]}"
    return str(argv[1]) if len(argv) > 1 else "command"


def _docker_call(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None,
    timeout: float,
    docker_runner: DockerRunner,
) -> subprocess.CompletedProcess[str]:
    try:
        return docker_runner(list(argv), timeout, env)
    except subprocess.TimeoutExpired:
        raise FixtureError(
            f"Docker {_docker_action(argv)} timed out after {timeout:.0f}s"
        ) from None
    except OSError:
        raise FixtureError("Docker CLI is unavailable or not permitted") from None


def _require_docker_ok(
    result: subprocess.CompletedProcess[str],
    action: str,
    secret_values: Sequence[str] = (),
) -> str:
    if result.returncode != 0:
        detail = redact_values(
            (result.stderr or result.stdout or "").strip(), secret_values
        )[-500:]
        suffix = f": {detail}" if detail else ""
        raise FixtureError(f"Docker {action} failed (exit {result.returncode}){suffix}")
    return (result.stdout or "").strip()


def _fixture_container_rows(
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
) -> list[dict[str, object]]:
    listing = _require_docker_ok(
        _docker_call(
            ["docker", "ps", "-aq", "--no-trunc", "--filter", f"label={FIXTURE_TOKEN_LABEL}"],
            env=docker_env,
            timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
            docker_runner=docker_runner,
        ),
        "ps",
    )
    ids = listing.split()
    if not ids:
        return []
    output = _require_docker_ok(
        _docker_call(
            ["docker", "inspect", "--format", "{{json .}}", *ids],
            env=docker_env,
            timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
            docker_runner=docker_runner,
        ),
        "inspect",
    )
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != len(ids):
        raise FixtureError("Docker container inspection count mismatch")
    try:
        rows = [json.loads(line) for line in lines]
    except json.JSONDecodeError:
        raise FixtureError("Docker container inspection was invalid") from None
    if any(
        not isinstance(row, dict)
        or not isinstance(row.get("Config"), dict)
        or not isinstance(row["Config"].get("Labels"), dict)
        for row in rows
    ):
        raise FixtureError("Docker container labels were unavailable")
    return rows


def _fixture_network_rows(
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
) -> list[dict[str, object]]:
    listing = _require_docker_ok(
        _docker_call(
            [
                "docker", "network", "ls", "-q", "--no-trunc",
                "--filter", f"label={FIXTURE_TOKEN_LABEL}",
            ],
            env=docker_env,
            timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
            docker_runner=docker_runner,
        ),
        "network ls",
    )
    ids = listing.split()
    if not ids:
        return []
    output = _require_docker_ok(
        _docker_call(
            ["docker", "network", "inspect", "--format", "{{json .}}", *ids],
            env=docker_env,
            timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
            docker_runner=docker_runner,
        ),
        "network inspect",
    )
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) != len(ids):
        raise FixtureError("Docker network inspection count mismatch")
    try:
        rows = [json.loads(line) for line in lines]
    except json.JSONDecodeError:
        raise FixtureError("Docker network inspection was invalid") from None
    if any(not isinstance(row, dict) or not isinstance(row.get("Labels"), dict) for row in rows):
        raise FixtureError("Docker network labels were unavailable")
    return rows


def _container_labels(row: Mapping[str, object]) -> dict[str, str]:
    config = row.get("Config")
    if not isinstance(config, dict):
        return {}
    labels = config.get("Labels")
    return labels if isinstance(labels, dict) else {}


def _verify_owned_container_row(
    row: Mapping[str, object],
    project: str,
    token: str,
    expiry: int,
) -> None:
    labels = _container_labels(row)
    service = labels.get(FIXTURE_SERVICE_LABEL)
    if service not in {"postgres", "redis"}:
        raise FixtureError("Refusing cleanup: prepush fixture ownership mismatch")
    if (
        labels.get(FIXTURE_TOKEN_LABEL) != token
        or labels.get(FIXTURE_PROJECT_LABEL) != project
        or labels.get(FIXTURE_EXPIRY_LABEL) != str(expiry)
    ):
        raise FixtureError("Refusing cleanup: prepush fixture ownership mismatch")
    if row.get("Name") != f"/{fixture_container_name(project, service)}":
        raise FixtureError("Refusing cleanup: prepush fixture container name mismatch")
    if not re.fullmatch(r"[0-9a-f]{64}", str(row.get("Id") or "")):
        raise FixtureError("Refusing cleanup: prepush fixture container identity mismatch")
    expected_image = POSTGRES_IMAGE_ID if service == "postgres" else REDIS_IMAGE_ID
    if row.get("Image") != expected_image:
        raise FixtureError("Refusing cleanup: prepush fixture image mismatch")


def _verify_owned_network_row(
    row: Mapping[str, object],
    project: str,
    token: str,
    expiry: int,
) -> None:
    labels = row.get("Labels")
    if not isinstance(labels, dict):
        raise FixtureError("Refusing cleanup: prepush fixture network labels unavailable")
    if (
        labels.get(FIXTURE_TOKEN_LABEL) != token
        or labels.get(FIXTURE_PROJECT_LABEL) != project
        or labels.get(FIXTURE_EXPIRY_LABEL) != str(expiry)
        or labels.get(FIXTURE_SERVICE_LABEL) != "network"
    ):
        raise FixtureError("Refusing cleanup: prepush fixture network ownership mismatch")
    if row.get("Name") != fixture_network_name(project):
        raise FixtureError("Refusing cleanup: prepush fixture network name mismatch")
    if not re.fullmatch(r"[0-9a-f]{64}", str(row.get("Id") or "")):
        raise FixtureError("Refusing cleanup: prepush fixture network identity mismatch")


def cleanup_fixture(
    project: str,
    token: str,
    expiry: int,
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
    expected_ids: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Remove only token-verified resources for this exact disposable fixture."""
    validate_fixture_identity(project, token, expiry)
    expected = dict(expected_ids or {})
    owned_containers: list[dict[str, object]] = []
    for row in _fixture_container_rows(docker_runner=docker_runner, docker_env=docker_env):
        if _container_labels(row).get(FIXTURE_TOKEN_LABEL) != token:
            continue
        _verify_owned_container_row(row, project, token, expiry)
        service = _container_labels(row).get(FIXTURE_SERVICE_LABEL, "")
        expected_id = expected.get(service)
        if expected_id is not None and row.get("Id") != expected_id:
            raise FixtureError("Refusing cleanup: prepush fixture container identity mismatch")
        owned_containers.append(row)
    owned_networks: list[dict[str, object]] = []
    for row in _fixture_network_rows(docker_runner=docker_runner, docker_env=docker_env):
        labels = row.get("Labels")
        if not isinstance(labels, dict) or labels.get(FIXTURE_TOKEN_LABEL) != token:
            continue
        _verify_owned_network_row(row, project, token, expiry)
        expected_network = expected.get("network")
        if expected_network is not None and row.get("Id") != expected_network:
            raise FixtureError("Refusing cleanup: prepush fixture network identity mismatch")
        owned_networks.append(row)

    removed_containers: list[str] = []
    if owned_containers:
        ids = [str(row["Id"]) for row in owned_containers]
        _require_docker_ok(
            _docker_call(
                ["docker", "rm", "--force", "--volumes", *ids],
                env=docker_env,
                timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                docker_runner=docker_runner,
            ),
            "rm",
        )
        removed_containers = ids
    removed_networks: list[str] = []
    if owned_networks:
        network_ids = [str(row["Id"]) for row in owned_networks]
        _require_docker_ok(
            _docker_call(
                ["docker", "network", "rm", *network_ids],
                env=docker_env,
                timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                docker_runner=docker_runner,
            ),
            "network rm",
        )
        removed_networks = network_ids

    remaining_containers = [
        row
        for row in _fixture_container_rows(docker_runner=docker_runner, docker_env=docker_env)
        if _container_labels(row).get(FIXTURE_TOKEN_LABEL) == token
    ]
    remaining_networks = [
        row
        for row in _fixture_network_rows(docker_runner=docker_runner, docker_env=docker_env)
        if isinstance(row.get("Labels"), dict)
        and row["Labels"].get(FIXTURE_TOKEN_LABEL) == token
    ]
    if remaining_containers or remaining_networks:
        ids = [
            str(row.get("Id") or "unknown")
            for row in (*remaining_containers, *remaining_networks)
        ]
        raise FixtureError(
            "prepush fixture resources remain after removal: " + ", ".join(ids)
        )
    return removed_containers, removed_networks


def _manual_review(
    project: str,
    *,
    reason: str,
    container_ids: Sequence[str] = (),
    network_ids: Sequence[str] = (),
) -> ManualReviewRequired:
    containers = ", ".join(container_ids) or "unknown"
    networks = ", ".join(network_ids) or "unknown"
    return ManualReviewRequired(
        f"MANUAL_REVIEW_REQUIRED: prepush fixture project={project} "
        f"container_ids={containers} network_ids={networks}; cleanup not proven ({reason}). "
        f"Inspect and remove only those exact resources labelled {FIXTURE_TOKEN_LABEL}; "
        "do not prune."
    )


def sweep_expired_prepush_fixtures(
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
    now: Callable[[], float] | None = None,
) -> None:
    """Reap only expired, validly labelled prepush fixtures; leave others untouched."""
    current = int(time.time() if now is None else now())
    expired: set[tuple[str, str, int]] = set()
    for row in _fixture_container_rows(docker_runner=docker_runner, docker_env=docker_env):
        labels = _container_labels(row)
        project = labels.get(FIXTURE_PROJECT_LABEL) or ""
        token = labels.get(FIXTURE_TOKEN_LABEL) or ""
        expiry_text = labels.get(FIXTURE_EXPIRY_LABEL) or ""
        if not (
            FIXTURE_PATTERN.fullmatch(project)
            and FIXTURE_TOKEN_PATTERN.fullmatch(token)
            and re.fullmatch(r"[0-9]{1,12}", expiry_text)
        ):
            continue
        expiry = int(expiry_text)
        if expiry <= current:
            expired.add((project, token, expiry))
    for row in _fixture_network_rows(docker_runner=docker_runner, docker_env=docker_env):
        labels = row.get("Labels")
        if not isinstance(labels, dict):
            continue
        project = labels.get(FIXTURE_PROJECT_LABEL) or ""
        token = labels.get(FIXTURE_TOKEN_LABEL) or ""
        expiry_text = labels.get(FIXTURE_EXPIRY_LABEL) or ""
        if not (
            FIXTURE_PATTERN.fullmatch(project)
            and FIXTURE_TOKEN_PATTERN.fullmatch(token)
            and re.fullmatch(r"[0-9]{1,12}", expiry_text)
        ):
            continue
        expiry = int(expiry_text)
        if expiry <= current:
            expired.add((project, token, expiry))
    for project, token, expiry in sorted(expired):
        cleanup_fixture(
            project,
            token,
            expiry,
            docker_runner=docker_runner,
            docker_env=docker_env,
        )


def _resolve_pinned_image(
    ref: str,
    expected_id: str,
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
) -> str:
    result = _docker_call(
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
        env=docker_env,
        timeout=DOCKER_PREFLIGHT_TIMEOUT_SECONDS,
        docker_runner=docker_runner,
    )
    if result.returncode != 0:
        raise FixtureError(
            f"Pinned image {ref} is not present locally; image pulls are disabled"
        )
    local = (result.stdout or "").strip()
    if local != expected_id:
        raise FixtureError(
            f"Local {ref} image digest {local} differs from the reviewed digest; "
            "refusing to start"
        )
    return expected_id


def _wait_postgres_ready(
    container_id: str,
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
    timeout: float = POSTGRES_READY_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    deadline = clock() + timeout
    while True:
        try:
            result = _docker_call(
                [
                    "docker", "exec", "-e", "PGPASSWORD", container_id, "psql",
                    "--host", "127.0.0.1", "--username", POSTGRES_USER,
                    "--dbname", POSTGRES_DATABASE, "--tuples-only", "--no-align",
                    "--command", "SELECT 1",
                ],
                env=docker_env,
                timeout=15,
                docker_runner=docker_runner,
            )
            if result.returncode == 0 and (result.stdout or "").strip() == "1":
                return
        except FixtureError:
            pass
        if clock() >= deadline:
            raise FixtureError("Disposable PostgreSQL did not become ready in time")
        sleep(1)


def _wait_redis_ready(
    container_id: str,
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
    timeout: float = REDIS_READY_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    deadline = clock() + timeout
    while True:
        try:
            result = _docker_call(
                ["docker", "exec", container_id, "redis-cli", "ping"],
                env=docker_env,
                timeout=15,
                docker_runner=docker_runner,
            )
            if result.returncode == 0 and (result.stdout or "").strip() == "PONG":
                return
        except FixtureError:
            pass
        if clock() >= deadline:
            raise FixtureError("Disposable Redis did not become ready in time")
        sleep(1)


def _published_loopback_port(
    container_id: str,
    container_port: int,
    *,
    docker_runner: DockerRunner,
    docker_env: Mapping[str, str],
) -> int:
    output = _require_docker_ok(
        _docker_call(
            ["docker", "port", container_id, f"{container_port}/tcp"],
            env=docker_env,
            timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
            docker_runner=docker_runner,
        ),
        "port",
    )
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    matches = [
        match
        for line in lines
        if (match := re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", line))
    ]
    if len(lines) != 1 or len(matches) != 1:
        raise FixtureError("Loopback fixture port was not uniquely published")
    port = int(matches[0].group(1))
    if not 1024 <= port <= 65535 or port in RESERVED_HOST_PORTS:
        raise FixtureError(f"Loopback fixture port {port} is outside the permitted range")
    return port


def _wait_loopback_tcp(
    port: int,
    *,
    probe: Callable[[tuple[str, int], float], object] = socket.create_connection,
    timeout: float = 30,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    deadline = clock() + timeout
    while True:
        try:
            connection = probe(("127.0.0.1", port), 2)
            close = getattr(connection, "close", None)
            if callable(close):
                close()
            return
        except OSError:
            if clock() >= deadline:
                raise FixtureError(
                    f"Disposable fixture port 127.0.0.1:{port} did not accept loopback connections"
                ) from None
            sleep(0.5)


def spawn_fixture_watchdog(
    project: str,
    expiry: int,
    token: str,
    *,
    root: Path = ROOT,
    source_env: Mapping[str, str] | None = None,
):
    """Start a detached TTL reaper for an abandoned fixture; never prints tokens."""
    log_dir = Path(root) / "outputs" / "dev-prepush"
    log_dir.mkdir(parents=True, exist_ok=True)
    env = docker_client_environment(source_env)
    env[FIXTURE_REAP_TOKEN_ENV] = token
    kwargs: dict[str, object] = {
        "cwd": str(root),
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    with open(log_dir / f"{project}.watchdog.log", "ab") as output:
        return subprocess.Popen(
            [
                sys.executable, "-m", "tools.dev.prepush",
                "--reap-fixture", project, str(expiry),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            **kwargs,
        )


def reap_fixture(
    project: str,
    expiry: int,
    *,
    token: str,
    docker_runner: DockerRunner | None = None,
    docker_env_source: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
) -> None:
    """Wait for the lease expiry, then remove only this token-verified fixture."""
    validate_fixture_identity(project, token, expiry)
    docker_runner = docker_runner or default_docker_runner
    docker_env = docker_client_environment(docker_env_source)
    remaining = int(expiry) - int(now())
    if remaining > 0:
        sleep(remaining)
    try:
        cleanup_fixture(
            project,
            token,
            expiry,
            docker_runner=docker_runner,
            docker_env=docker_env,
        )
    except (FixtureError, ValueError, OSError) as exc:
        raise _manual_review(project, reason=str(exc)) from None


def _pytest_summary(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip().strip("=").strip()
        if re.search(r"\b\d+ (?:passed|failed|skipped|error|errors|warnings?)\b", stripped):
            return stripped[:200]
    return ""


def run_docker_integration(
    root: Path,
    targets: Sequence[str] | None = None,
    *,
    out: TextIO | None = None,
    docker_runner: DockerRunner | None = None,
    command_runner: EnvCommandRunner | None = None,
    timeout_seconds: int = DEFAULT_INTEGRATION_TIMEOUT_SECONDS,
    ttl_seconds: int = FIXTURE_TTL_SECONDS,
    spawn_watchdog: bool = True,
    docker_env_source: Mapping[str, str] | None = None,
    tcp_probe: Callable[[tuple[str, int], float], object] | None = None,
    now: Callable[[], float] | None = None,
) -> tuple[bool, str, str]:
    """Run PostgreSQL/Redis integration tests in a bounded disposable Docker fixture."""
    root = Path(root).resolve()
    out = out or sys.stdout
    docker_runner = docker_runner or default_docker_runner
    command_runner = command_runner or default_integration_command_runner
    if not 1 <= timeout_seconds <= MAX_INTEGRATION_TIMEOUT_SECONDS:
        raise PrepushError(
            f"integration timeout must be between 1 and {MAX_INTEGRATION_TIMEOUT_SECONDS} seconds"
        )
    if ttl_seconds < 1:
        raise PrepushError("fixture TTL must be positive")
    resolved = resolve_integration_targets(
        root,
        [target for target in (targets or ()) if target not in CORE_INTEGRATION_TARGETS],
    )
    detail = "disposable PostgreSQL 17 + Redis 7 Docker fixture"
    source_env = os.environ if docker_env_source is None else docker_env_source
    password = secrets.token_urlsafe(24)
    secret_values: list[str] = [password]
    docker_env = docker_client_environment(source_env)
    postgres_create_env = {**docker_env, "POSTGRES_PASSWORD": password}
    postgres_exec_env = {**docker_env, "PGPASSWORD": password}
    probe = tcp_probe or socket.create_connection
    created_ids: dict[str, str] = {}
    watchdog = None
    try:
        validate_compose_image_pins(root)
        preflight = _docker_call(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            env=docker_env,
            timeout=DOCKER_PREFLIGHT_TIMEOUT_SECONDS,
            docker_runner=docker_runner,
        )
        if preflight.returncode != 0:
            raise FixtureError(
                "Docker daemon is unavailable or the current user lacks permission; "
                "refusing before starting containers"
            )
        postgres_image_id = _resolve_pinned_image(
            POSTGRES_IMAGE_REF,
            POSTGRES_IMAGE_ID,
            docker_runner=docker_runner,
            docker_env=docker_env,
        )
        redis_image_id = _resolve_pinned_image(
            REDIS_IMAGE_REF,
            REDIS_IMAGE_ID,
            docker_runner=docker_runner,
            docker_env=docker_env,
        )
        try:
            sweep_expired_prepush_fixtures(
                docker_runner=docker_runner,
                docker_env=docker_env,
                now=now,
            )
        except (FixtureError, ValueError, OSError) as exc:
            raise _manual_review("expired-fixture-sweep", reason=str(exc)) from None

        project = f"mjobs-prepush-{secrets.token_hex(6)}"
        token = secrets.token_hex(16)
        current = time.time() if now is None else now()
        expiry = int(current + max(ttl_seconds, timeout_seconds + 300))
        validate_fixture_identity(project, token, expiry)
        try:
            if spawn_watchdog:
                watchdog = spawn_fixture_watchdog(
                    project, expiry, token, root=root, source_env=source_env
                )
            network_id = _require_docker_ok(
                _docker_call(
                    build_network_create_args(project, token, expiry),
                    env=docker_env,
                    timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                    docker_runner=docker_runner,
                ),
                "network create",
            )
            if not re.fullmatch(r"[0-9a-f]{64}", network_id):
                raise FixtureError("Docker returned an unexpected network identity")
            created_ids["network"] = network_id
            postgres_id = _require_docker_ok(
                _docker_call(
                    build_postgres_create_args(
                        project, token, expiry, postgres_image_id, network_id
                    ),
                    env=postgres_create_env,
                    timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                    docker_runner=docker_runner,
                ),
                "create postgres",
            )
            if not re.fullmatch(r"[0-9a-f]{64}", postgres_id):
                raise FixtureError("Docker returned an unexpected PostgreSQL container identity")
            created_ids["postgres"] = postgres_id
            redis_id = _require_docker_ok(
                _docker_call(
                    build_redis_create_args(
                        project, token, expiry, redis_image_id, network_id
                    ),
                    env=docker_env,
                    timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                    docker_runner=docker_runner,
                ),
                "create redis",
            )
            if not re.fullmatch(r"[0-9a-f]{64}", redis_id):
                raise FixtureError("Docker returned an unexpected Redis container identity")
            created_ids["redis"] = redis_id
            for container_id in (postgres_id, redis_id):
                _require_docker_ok(
                    _docker_call(
                        ["docker", "start", container_id],
                        env=docker_env,
                        timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                        docker_runner=docker_runner,
                    ),
                    "start",
                )
            _wait_postgres_ready(
                postgres_id, docker_runner=docker_runner, docker_env=postgres_exec_env
            )
            _wait_redis_ready(
                redis_id, docker_runner=docker_runner, docker_env=docker_env
            )
            postgres_port = _published_loopback_port(
                postgres_id,
                5432,
                docker_runner=docker_runner,
                docker_env=docker_env,
            )
            redis_port = _published_loopback_port(
                redis_id,
                6379,
                docker_runner=docker_runner,
                docker_env=docker_env,
            )
            _wait_loopback_tcp(postgres_port, probe=probe)
            _wait_loopback_tcp(redis_port, probe=probe)
            for database in FIXTURE_EXTRA_DATABASES:
                _require_docker_ok(
                    _docker_call(
                        [
                            "docker", "exec", "-e", "PGPASSWORD", postgres_id, "psql",
                            "--host", "127.0.0.1", "--username", POSTGRES_USER,
                            "--dbname", POSTGRES_DATABASE, "-v", "ON_ERROR_STOP=1",
                            "-c", f'CREATE DATABASE "{database}"',
                        ],
                        env=postgres_exec_env,
                        timeout=DOCKER_OPERATION_TIMEOUT_SECONDS,
                        docker_runner=docker_runner,
                    ),
                    f"create database {database}",
                    secret_values,
                )
            child_env = integration_child_environment(
                source_env,
                password=password,
                postgres_port=postgres_port,
                redis_port=redis_port,
            )
            secret_values.extend(
                value for key, value in child_env.items()
                if key.endswith("POSTGRES_URL")
            )
            print(
                f"Disposable prepush fixture {project}: PostgreSQL 17 on "
                f"127.0.0.1:{postgres_port}, Redis 7 on 127.0.0.1:{redis_port}",
                file=out,
                flush=True,
            )
            command = [sys.executable, "-m", "pytest", "-q", *resolved]
            try:
                result = command_runner(command, root, float(timeout_seconds), child_env)
            except subprocess.TimeoutExpired:
                raise FixtureError(
                    f"Integration tests exceeded the {timeout_seconds}-second timeout"
                ) from None
            except OSError:
                raise FixtureError("Integration test command could not be started") from None
            combined = (
                (result.stdout or "") + "\n" + (result.stderr or "")
            ).strip()
            safe_output = redact_values(combined, secret_values)
            if result.returncode != 0:
                return (
                    False,
                    detail,
                    safe_output[-OUTPUT_TAIL_CHARS:]
                    or f"integration tests exited {result.returncode}",
                )
            summary = _pytest_summary(safe_output)
            return (
                True,
                f"{detail}; {len(resolved)} target(s)"
                + (f"; {summary}" if summary else ""),
                "",
            )
        except FixtureError as exc:
            return False, detail, redact_values(str(exc), secret_values)
        except OSError as exc:
            return False, detail, redact_values(f"fixture setup failed: {exc}", secret_values)
        finally:
            cleanup_error: str | None = None
            try:
                cleanup_fixture(
                    project,
                    token,
                    expiry,
                    docker_runner=docker_runner,
                    docker_env=docker_env,
                    expected_ids=created_ids,
                )
            except (FixtureError, ValueError, OSError) as exc:
                cleanup_error = str(exc)
            if cleanup_error is None:
                print(f"Disposed prepush fixture {project}", file=out, flush=True)
                if watchdog is not None and watchdog.poll() is None:
                    try:
                        watchdog.terminate()
                    except OSError:
                        pass
            else:
                print(
                    f"MANUAL_REVIEW_REQUIRED: prepush fixture project={project} "
                    f"cleanup not proven ({cleanup_error})",
                    file=sys.stderr,
                    flush=True,
                )
            if cleanup_error is not None:
                container_ids = [
                    created_ids[service]
                    for service in ("postgres", "redis")
                    if service in created_ids
                ]
                network_ids = (
                    [created_ids["network"]] if "network" in created_ids else []
                )
                raise _manual_review(
                    project,
                    reason=cleanup_error,
                    container_ids=container_ids,
                    network_ids=network_ids,
                )
    except FixtureError as exc:
        return False, detail, redact_values(str(exc), secret_values)
    except OSError as exc:
        return False, detail, redact_values(f"fixture setup failed: {exc}", secret_values)


@dataclass
class Step:
    name: str
    commands: list[list[str]] = field(default_factory=list)
    skip_reason: str | None = None
    description: str = ""
    internal: Callable[[], tuple[bool, str, str]] | None = None


def build_steps(
    root: Path,
    base: str,
    changed_paths: Sequence[str],
    *,
    skip_web: bool,
    out: TextIO | None = None,
    integration: bool = False,
    integration_targets: Sequence[str] | None = None,
    integration_runner: (
        Callable[[Path, Sequence[str], TextIO], tuple[bool, str, str]] | None
    ) = None,
    integration_timeout_seconds: int = DEFAULT_INTEGRATION_TIMEOUT_SECONDS,
) -> list[Step]:
    root = root.resolve()
    steps: list[Step] = []

    steps.append(Step(
        name="diff-check",
        commands=[
            ["git", "diff", "--check", "HEAD"],
            ["git", "diff", "--check", f"{base}...HEAD"],
        ],
        description="whitespace and patch-integrity check",
    ))

    steps.append(Step(
        name="repository-policy",
        commands=[[sys.executable, "-m", "tools.ci.check_repository"]],
        description="repository policy and curated documentation check",
    ))

    def secret_scan() -> tuple[bool, str, str]:
        result = scan_secrets(root, base)
        findings = result["findings"]
        detail = (
            f"{result['scanned_files']} working-tree file(s), "
            f"{result['branch_diff_lines']} branch-diff line(s)"
        )
        if findings:
            return False, detail, "Secret scan findings (values redacted):\n" + format_findings(findings)
        return True, detail, ""

    steps.append(Step(
        name="secret-scan",
        description=f"working tree plus branch diff {base}...HEAD (no history-wide scan)",
        internal=secret_scan,
    ))

    targets, broad = select_python_targets(root, changed_paths)
    if broad:
        steps.append(Step(
            name="python-tests",
            commands=[[sys.executable, "-m", "pytest", "-q", "tests/unit"]],
            description="broad unit suite: " + "; ".join(broad[:3]),
        ))
    elif targets:
        steps.append(Step(
            name="python-tests",
            commands=[[sys.executable, "-m", "pytest", "-q", *targets]],
            description="scoped tests: " + " ".join(targets),
        ))
    else:
        steps.append(Step(name="python-tests", skip_reason="no changed Python targets"))

    if skip_web:
        steps.append(Step(name="web", skip_reason="disabled by --skip-web"))
    else:
        web_commands, reason = select_web_commands(root, changed_paths)
        if web_commands:
            steps.append(Step(
                name="web",
                commands=web_commands,
                description="lint/typecheck and scoped Vitest where feasible",
            ))
        else:
            steps.append(Step(name="web", skip_reason=reason or "no changed web files"))

    if integration:
        resolved_targets = resolve_integration_targets(root, integration_targets)
        description = (
            "disposable PostgreSQL 17 + Redis 7 in Docker; pytest -q "
            + " ".join(resolved_targets)
        )

        def integration_step() -> tuple[bool, str, str]:
            if integration_runner is not None:
                return integration_runner(
                    root, resolved_targets, out if out is not None else sys.stdout
                )
            return run_docker_integration(
                root,
                resolved_targets,
                out=out,
                timeout_seconds=integration_timeout_seconds,
            )

        steps.append(Step(
            name="docker-integration",
            description=description,
            internal=integration_step,
        ))
    return steps


def run_prepush(
    root: Path = ROOT,
    base: str = DEFAULT_BASE,
    *,
    skip_web: bool = False,
    dry_run: bool = False,
    budget_seconds: int = DEFAULT_BUDGET_SECONDS,
    python_timeout_seconds: int | None = None,
    web_timeout_seconds: int | None = None,
    runner: Callable[[Sequence[str], Path, float], subprocess.CompletedProcess[str]] | None = None,
    out: TextIO | None = None,
    integration: bool = False,
    integration_targets: Sequence[str] | None = None,
    integration_runner: (
        Callable[[Path, Sequence[str], TextIO], tuple[bool, str, str]] | None
    ) = None,
    integration_timeout_seconds: int = DEFAULT_INTEGRATION_TIMEOUT_SECONDS,
) -> int:
    """Run the local pre-push steps and return the exit-code verdict."""
    root = Path(root).resolve()
    out = out or sys.stdout
    runner = runner or default_runner
    for flag, value in (
        ("--python-timeout-seconds", python_timeout_seconds),
        ("--web-timeout-seconds", web_timeout_seconds),
    ):
        if value is not None and value <= 0:
            print(f"PREPUSH: FAIL - {flag} must be positive", file=out)
            return 1
    phase_overrides = [
        value for value in (python_timeout_seconds, web_timeout_seconds)
        if value is not None
    ]
    effective_budget = max([budget_seconds, *phase_overrides])
    budget_label = f"{effective_budget}s" + (
        f" + integration {integration_timeout_seconds}s" if integration else ""
    )
    print(f"MJobs prepush - base {base} - runtime budget {budget_label}", file=out)
    try:
        changed_paths = collect_changed_paths(root, base)
    except PrepushError as exc:
        print(f"PREPUSH: FAIL - {exc}", file=out)
        return 1
    print(f"Changed files vs {base}: {len(changed_paths)}", file=out)
    try:
        steps = build_steps(
            root,
            base,
            changed_paths,
            skip_web=skip_web,
            out=out,
            integration=integration,
            integration_targets=integration_targets,
            integration_runner=integration_runner,
            integration_timeout_seconds=integration_timeout_seconds,
        )
    except PrepushError as exc:
        print(f"PREPUSH: FAIL - {exc}", file=out)
        return 1
    if dry_run:
        for step in steps:
            if step.skip_reason:
                print(f"PLAN {step.name}: SKIP - {step.skip_reason}", file=out)
            elif step.internal is not None:
                print(f"PLAN {step.name}: {step.description}", file=out)
            else:
                for command in step.commands:
                    print(f"PLAN {step.name}: {display_command(command)}", file=out)
        print(f"PREPUSH: DRY-RUN ({len(steps)} step(s), no checks executed)", file=out)
        return 0

    started = time.monotonic()
    failed = False
    manual_review = False
    step_results: list[tuple[str, str]] = []
    for step in steps:
        if step.skip_reason:
            print(f"[SKIP] {step.name} - {step.skip_reason}", file=out)
            step_results.append((step.name, "SKIP"))
            continue
        phase_timeout = {
            "python-tests": python_timeout_seconds,
            "web": web_timeout_seconds,
        }.get(step.name)
        if step.name != "docker-integration":
            elapsed = time.monotonic() - started
            if effective_budget - elapsed <= 0:
                message = (
                    f"[FAIL] {step.name} - runtime budget exhausted after {elapsed:.1f}s "
                    f"(budget {effective_budget}s); raise --budget-seconds or a per-phase timeout"
                )
                print(message, file=out)
                failed = True
                step_results.append((step.name, "FAIL"))
                break
        step_started = time.monotonic()
        ok = True
        detail = ""
        failure_output = ""
        if step.internal is not None:
            try:
                ok, detail, failure_output = step.internal()
            except ManualReviewRequired as exc:
                ok = False
                failure_output = str(exc)
                manual_review = True
            except (PrepushError, OSError, ValueError) as exc:
                ok = False
                failure_output = str(exc)
        else:
            for command in step.commands:
                elapsed_total = time.monotonic() - started
                remaining = effective_budget - elapsed_total
                if remaining <= 0:
                    ok = False
                    failure_output = (
                        f"command: {display_command(command)}\n"
                        f"runtime budget exhausted after {elapsed_total:.1f}s "
                        f"(budget {effective_budget}s); raise --budget-seconds or a phase timeout"
                    )
                    break
                timeout = remaining
                if phase_timeout is not None:
                    phase_remaining = phase_timeout - (time.monotonic() - step_started)
                    if phase_remaining <= 0:
                        ok = False
                        flag_hint = (
                            "--python-timeout-seconds"
                            if step.name == "python-tests" else "--web-timeout-seconds"
                        )
                        failure_output = (
                            f"command: {display_command(command)}\n"
                            f"{step.name} phase timeout exhausted after {phase_timeout}s; "
                            f"raise {flag_hint} or --budget-seconds"
                        )
                        break
                    timeout = min(timeout, phase_remaining)
                try:
                    result = runner(command, root, timeout)
                except subprocess.TimeoutExpired:
                    ok = False
                    flag_hint = {
                        "python-tests": "--python-timeout-seconds",
                        "web": "--web-timeout-seconds",
                    }.get(step.name, "--budget-seconds")
                    failure_output = (
                        f"command: {display_command(command)}\n"
                        f"{step.name} timed out after {timeout:.1f}s; "
                        f"raise {flag_hint} or --budget-seconds"
                    )
                    break
                except OSError as exc:
                    ok = False
                    failure_output = (
                        f"command: {display_command(command)}\n{exc}"
                    )
                    break
                if result.returncode != 0:
                    ok = False
                    combined = (result.stdout or "") + "\n" + (result.stderr or "")
                    failure_output = (
                        f"command: {display_command(command)}\n"
                        + redact(combined.strip()[-OUTPUT_TAIL_CHARS:])
                    )
                    break
            if ok:
                detail = step.description
        elapsed_step = time.monotonic() - step_started
        print(
            f"[{'PASS' if ok else 'FAIL'}] {step.name} ({elapsed_step:.1f}s)"
            + (f" - {detail}" if detail else ""),
            file=out,
        )
        step_results.append((step.name, "PASS" if ok else "FAIL"))
        if not ok:
            failed = True
            if failure_output:
                print(redact(failure_output), file=out)
            break
    total = time.monotonic() - started
    head = _run_git(root, "rev-parse", "--short=12", "HEAD")
    if head.returncode == 0 and head.stdout.strip():
        dirty = _run_git(root, "status", "--porcelain").stdout.strip()
        print(
            f"Revision: {head.stdout.strip()} ({'dirty' if dirty else 'clean'})",
            file=out,
        )
    base_commit = _run_git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if base_commit.returncode == 0 and base_commit.stdout.strip():
        print(f"Base: {base} ({base_commit.stdout.strip()[:12]})", file=out)
    if step_results:
        print(
            "Steps: " + " ".join(f"{name}={status}" for name, status in step_results),
            file=out,
        )
    print(f"Runtime: {total:.1f}s / {effective_budget}s budget", file=out)
    verdict = "PASS" if not failed else (
        "FAIL (manual review required)" if manual_review else "FAIL"
    )
    print(f"PREPUSH: {verdict}", file=out)
    if manual_review:
        return 3
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository/worktree root")
    parser.add_argument("--base", default=DEFAULT_BASE, help="base revision (default: origin/main)")
    parser.add_argument("--skip-web", action="store_true", help="skip web lint/typecheck/Vitest")
    parser.add_argument("--dry-run", action="store_true", help="print planned steps without running")
    parser.add_argument(
        "--budget-seconds",
        type=int,
        default=DEFAULT_BUDGET_SECONDS,
        help=f"total runtime budget in seconds (default: {DEFAULT_BUDGET_SECONDS})",
    )
    parser.add_argument(
        "--python-timeout-seconds",
        type=int,
        default=None,
        help=(
            "optional timeout override for the python-tests phase in seconds; "
            "extends the fast budget when larger"
        ),
    )
    parser.add_argument(
        "--web-timeout-seconds",
        type=int,
        default=None,
        help=(
            "optional timeout override for the web phase in seconds; "
            "extends the fast budget when larger"
        ),
    )
    parser.add_argument(
        "--integration",
        action="store_true",
        help=(
            "also run PostgreSQL/Redis integration tests in a bounded disposable "
            "local Docker fixture"
        ),
    )
    parser.add_argument(
        "--integration-target",
        action="append",
        dest="integration_targets",
        default=[],
        metavar="PATH",
        help=(
            "additional allowlisted tests/integration/test_*.py target "
            "(optionally file::Class::test); repeatable; requires --integration"
        ),
    )
    parser.add_argument(
        "--integration-timeout-seconds",
        type=int,
        default=DEFAULT_INTEGRATION_TIMEOUT_SECONDS,
        help=(
            "timeout for the Docker integration test command in seconds "
            f"(default: {DEFAULT_INTEGRATION_TIMEOUT_SECONDS})"
        ),
    )
    parser.add_argument(
        "--reap-fixture",
        nargs=2,
        metavar=("PROJECT", "EXPIRY"),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if args.reap_fixture:
        project, expiry_text = args.reap_fixture
        try:
            expiry = int(expiry_text)
        except ValueError:
            print("Prepush fixture reaper: invalid expiry", file=sys.stderr)
            return 1
        try:
            reap_fixture(
                project,
                expiry,
                token=os.environ.get(FIXTURE_REAP_TOKEN_ENV, ""),
            )
        except ManualReviewRequired as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return 3
        except (PrepushError, ValueError, OSError) as exc:
            print(f"Prepush fixture reaper failed: {exc}", file=sys.stderr, flush=True)
            return 1
        return 0
    if args.budget_seconds <= 0:
        parser.error("--budget-seconds must be positive")
    if args.python_timeout_seconds is not None and args.python_timeout_seconds <= 0:
        parser.error("--python-timeout-seconds must be positive")
    if args.web_timeout_seconds is not None and args.web_timeout_seconds <= 0:
        parser.error("--web-timeout-seconds must be positive")
    if args.integration_targets and not args.integration:
        parser.error("--integration-target requires --integration")
    if not 1 <= args.integration_timeout_seconds <= MAX_INTEGRATION_TIMEOUT_SECONDS:
        parser.error(
            "--integration-timeout-seconds must be between 1 and "
            f"{MAX_INTEGRATION_TIMEOUT_SECONDS}"
        )
    return run_prepush(
        root=args.root,
        base=args.base,
        skip_web=args.skip_web,
        dry_run=args.dry_run,
        budget_seconds=args.budget_seconds,
        python_timeout_seconds=args.python_timeout_seconds,
        web_timeout_seconds=args.web_timeout_seconds,
        integration=args.integration,
        integration_targets=args.integration_targets or None,
        integration_timeout_seconds=args.integration_timeout_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
