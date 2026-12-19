"""Fast local pre-push validation for MJobs.

One command mirrors the fast CI gates that can run locally: whitespace/diff
check, repository policy, a scoped secret scan (working tree plus branch diff,
never a full-history scan), scoped Python unit tests and scoped web checks.
Exit status is the verdict. Secret findings never print matched text.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Callable, Sequence, TextIO

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = "origin/main"
DEFAULT_BUDGET_SECONDS = 240
OUTPUT_TAIL_CHARS = 4000
MAX_FINDINGS_PRINTED = 20


class PrepushError(RuntimeError):
    """A deterministic pre-push setup or input error."""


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
    return steps


def run_prepush(
    root: Path = ROOT,
    base: str = DEFAULT_BASE,
    *,
    skip_web: bool = False,
    dry_run: bool = False,
    budget_seconds: int = DEFAULT_BUDGET_SECONDS,
    runner: Callable[[Sequence[str], Path, float], subprocess.CompletedProcess[str]] | None = None,
    out: TextIO | None = None,
) -> int:
    """Run the local pre-push steps and return the exit-code verdict."""
    root = Path(root).resolve()
    out = out or sys.stdout
    runner = runner or default_runner
    print(f"MJobs prepush - base {base} - runtime budget {budget_seconds}s", file=out)
    try:
        changed_paths = collect_changed_paths(root, base)
    except PrepushError as exc:
        print(f"PREPUSH: FAIL - {exc}", file=out)
        return 1
    print(f"Changed files vs {base}: {len(changed_paths)}", file=out)
    steps = build_steps(root, base, changed_paths, skip_web=skip_web)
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
    for step in steps:
        if step.skip_reason:
            print(f"[SKIP] {step.name} - {step.skip_reason}", file=out)
            continue
        remaining = budget_seconds - (time.monotonic() - started)
        if remaining <= 0:
            print(f"[FAIL] {step.name} - runtime budget exhausted", file=out)
            failed = True
            break
        step_started = time.monotonic()
        ok = True
        detail = ""
        failure_output = ""
        if step.internal is not None:
            try:
                ok, detail, failure_output = step.internal()
            except (PrepushError, OSError, ValueError) as exc:
                ok = False
                failure_output = str(exc)
        else:
            for command in step.commands:
                remaining = budget_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    ok = False
                    failure_output = "runtime budget exhausted"
                    break
                try:
                    result = runner(command, root, remaining)
                except subprocess.TimeoutExpired:
                    ok = False
                    failure_output = f"timed out after {remaining:.1f}s"
                    break
                except OSError as exc:
                    ok = False
                    failure_output = str(exc)
                    break
                if result.returncode != 0:
                    ok = False
                    combined = (result.stdout or "") + "\n" + (result.stderr or "")
                    failure_output = redact(combined.strip()[-OUTPUT_TAIL_CHARS:])
                    break
            if ok:
                detail = step.description
        elapsed_step = time.monotonic() - step_started
        print(
            f"[{'PASS' if ok else 'FAIL'}] {step.name} ({elapsed_step:.1f}s)"
            + (f" - {detail}" if detail else ""),
            file=out,
        )
        if not ok:
            failed = True
            if failure_output:
                print(redact(failure_output), file=out)
            break
    total = time.monotonic() - started
    print(f"Runtime: {total:.1f}s / {budget_seconds}s budget", file=out)
    print(f"PREPUSH: {'FAIL' if failed else 'PASS'}", file=out)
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
    args = parser.parse_args(argv)
    if args.budget_seconds <= 0:
        parser.error("--budget-seconds must be positive")
    return run_prepush(
        root=args.root,
        base=args.base,
        skip_web=args.skip_web,
        dry_run=args.dry_run,
        budget_seconds=args.budget_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
