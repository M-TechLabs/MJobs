"""Read-only MJ-REQ-290 implementation-phase readback; never acceptance authority.

The command parses the Phase A-W checklist from the delivery-control area
specification, validates an explicit per-criterion readback ledger, resolves
every named evidence path inside the repository, and renders deterministic JSON
or Markdown. It executes no product tests, changes no canonical planning record,
and never authorizes issue closure. A PASS criterion requires a check executed
locally on the readback source; recorded or source-only evidence can only yield
PARTIAL, NOT_RUN or BLOCKED. The local evidence consumer also requires every
cited evidence path and linked protected receipt to have an exact SHA-256
binding of checkout-independent canonical bytes and rejects stale or unbound
evidence before deriving any criterion disposition.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import re
import subprocess
import tarfile
import io
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = "docs/spec/areas/delivery_control.md"
LEDGER_PATH = "planning/acceptance/MJ-REQ-290-phase-readback.json"
REQUIREMENT_ID = "MJ-REQ-290"
ISSUE = 291
CLAIM_SCOPE = "IMPLEMENTATION_PHASE_READBACK_NOT_CANONICAL_ACCEPTANCE"
STATUSES = ("PASS", "PARTIAL", "NOT_RUN", "BLOCKED")
VERIFICATIONS = (
    "LOCAL_EXECUTED", "RECORDED_EVIDENCE", "SOURCE_PRESENT", "NOT_EXECUTED",
)
ALLOWED_VERIFICATION = {
    "PASS": frozenset({"LOCAL_EXECUTED"}),
    "PARTIAL": frozenset({"LOCAL_EXECUTED", "RECORDED_EVIDENCE", "SOURCE_PRESENT"}),
    "NOT_RUN": frozenset({"NOT_EXECUTED", "RECORDED_EVIDENCE", "SOURCE_PRESENT"}),
    "BLOCKED": frozenset({"NOT_EXECUTED", "RECORDED_EVIDENCE", "SOURCE_PRESENT"}),
}
TOP_KEYS = frozenset({
    "schema_version", "requirement_id", "issue", "claim_scope",
    "recorded_at_utc", "tested_source_commit", "tested_source_tree",
    "specification", "environment", "open_dependencies", "executed_checks",
    "evidence_bindings", "phases",
})
OPTIONAL_TOP_KEYS = frozenset({"protected_receipts"})
PHASE_KEYS = frozenset({"letter", "title", "items"})
ITEM_REQUIRED_KEYS = frozenset({"criterion", "status", "verification", "evidence"})
ITEM_OPTIONAL_KEYS = frozenset({"gap", "blocked_by"})
ENVIRONMENT_KEYS = frozenset({
    "checked_at_utc", "free_physical_gib", "committed_percent", "os",
})
DEPENDENCY_KEYS = frozenset({"issue", "requirement", "state", "affects"})
CHECK_KEYS = frozenset({"command", "result"})
RECEIPT_KEYS = frozenset({"path", "sha256", "evidence_id"})
EVIDENCE_BINDING_KEYS = frozenset({"path", "sha256"})
COMMITTED_FILE_BINDING_KEYS = frozenset({"path", "sha256", "commit"})
DIRECTORY_BINDING_KEYS = frozenset({"path", "sha256", "commit", "manifest"})
DIRECTORY_DIGEST_IGNORED_NAMES = frozenset({
    "__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", "dist", "build", "coverage",
})
DIRECTORY_DIGEST_IGNORED_SUFFIXES = (".pyc", ".pyo")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
REQUIREMENT_RE = re.compile(r"^MJ-REQ-[0-9]{3}$")
PHASE_HEADING = re.compile(r"^## PHASE ([A-Z]) — (.+?)[ \t]*$", re.MULTILINE)
SECTION_290 = re.compile(
    r"^# 290\. IMPLEMENTATION PHASES[ \t]*$(.*?)(?=^# 291\. )",
    re.MULTILINE | re.DOTALL,
)


def parse_phases(spec_text: str) -> list[dict[str, Any]]:
    """Parse the ordered Phase A-W checklist from the delivery-control spec."""
    normalized = spec_text.replace("\r\n", "\n")
    section = SECTION_290.search(normalized)
    if section is None:
        raise ValueError("Section 290 IMPLEMENTATION PHASES is missing from the specification")
    text = section.group(1)
    headings = list(PHASE_HEADING.finditer(text))
    if not headings:
        raise ValueError("Section 290 contains no PHASE headings")
    phases: list[dict[str, Any]] = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        letter = heading.group(1)
        expected = chr(ord("A") + index)
        if letter != expected:
            raise ValueError(
                f"Specification phases must be contiguous from A; expected {expected}, found {letter}"
            )
        title = heading.group(2).strip()
        if not title:
            raise ValueError(f"Phase {letter} has no title")
        body = text[heading.end():end]
        items: list[str] = []
        for block in re.findall(r"```text[ \t]*\n(.*?)```", body, re.DOTALL):
            for line in block.splitlines():
                criterion = line.strip()
                if not criterion:
                    continue
                if criterion in items:
                    raise ValueError(f"Phase {letter} repeats checklist item: {criterion}")
                items.append(criterion)
        if not items:
            prose = [
                line.strip() for line in body.splitlines()
                if line.strip() and not line.strip().startswith("```")
            ]
            if not prose:
                raise ValueError(f"Phase {letter} has no checklist items or prose")
            items.append(prose[0])
        phases.append({"letter": letter, "title": title, "items": items})
    return phases


def _utc_error(value: Any, label: str) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return f"{label} must be a non-empty UTC timestamp"
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return f"{label} must be an ISO-8601 timestamp"
    if stamp.tzinfo is None or stamp.utcoffset() != timezone.utc.utcoffset(stamp):
        return f"{label} must be in UTC"
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _reject_json_constant(value: str) -> Any:
    """Reject non-standard JSON constants such as NaN and Infinity."""
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


def _directory_manifest_files(
    target: Path, entry: str
) -> tuple[list[tuple[Path, str]], str | None]:
    """Return included evidence files in deterministic manifest order."""
    files: list[tuple[Path, str]] = []
    for current, dirnames, filenames in os.walk(target, topdown=True, followlinks=False):
        kept: list[str] = []
        for name in sorted(dirnames):
            if name in DIRECTORY_DIGEST_IGNORED_NAMES or name.startswith("."):
                continue
            directory = Path(current) / name
            if directory.is_symlink():
                return [], f"evidence directory contains an unsupported entry: {entry}"
            kept.append(name)
        dirnames[:] = kept
        for filename in sorted(filenames):
            if filename.startswith(".") or filename.endswith(DIRECTORY_DIGEST_IGNORED_SUFFIXES):
                continue
            path = Path(current) / filename
            if path.is_symlink() or not path.is_file():
                return [], f"evidence directory contains an unsupported entry: {entry}"
            files.append((path, path.relative_to(target).as_posix()))
    return files, None


def _evidence_error(root: Path, entry: Any) -> str | None:
    if not isinstance(entry, str) or not entry or entry != entry.strip():
        return "evidence entries must be non-empty relative paths"
    if "\\" in entry or entry.startswith("/") or PureWindowsPath(entry).drive:
        return f"evidence path must be a relative POSIX path: {entry}"
    pure = PurePosixPath(entry)
    if not pure.parts or any(part in ("", ".", "..") for part in pure.parts):
        return f"evidence path must stay inside the repository: {entry}"
    target = root.joinpath(*pure.parts)
    try:
        resolved = target.resolve(strict=True)
    except (OSError, RuntimeError):
        return f"evidence path does not exist: {entry}"
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        return f"evidence path escapes the repository: {entry}"
    try:
        if resolved.is_dir():
            files, directory_problem = _directory_manifest_files(resolved, entry)
            if directory_problem:
                return directory_problem
            if not files:
                return f"evidence directory is empty: {entry}"
        elif resolved.is_file():
            if resolved.stat().st_size == 0:
                return f"evidence file is empty: {entry}"
        else:
            return f"evidence path is not a file or directory: {entry}"
    except OSError:
        return f"evidence path is unreadable: {entry}"
    return None


def _canonical_evidence_bytes(data: bytes) -> bytes:
    """Return evidence bytes that are stable across Git line-ending checkouts.

    Git may check out text files with CRLF on Windows while the repository blob
    and Linux CI checkouts use LF. Text evidence (no NUL byte) is normalized to
    LF; binary evidence is hashed byte-for-byte.
    """
    if b"\x00" in data:
        return data
    return data.replace(b"\r\n", b"\n")


def _evidence_digest(root: Path, entry: str) -> tuple[str | None, str | None]:
    """Hash one evidence file or a deterministic canonical directory manifest."""
    target = root.joinpath(*PurePosixPath(entry).parts).resolve()
    try:
        if target.is_file():
            canonical = _canonical_evidence_bytes(target.read_bytes())
            return hashlib.sha256(canonical).hexdigest(), None
        files, directory_problem = _directory_manifest_files(target, entry)
        if directory_problem:
            return None, directory_problem
        entries: list[str] = []
        for path, relative in files:
            try:
                raw = path.read_bytes()
            except OSError:
                return None, f"evidence directory entry is unreadable: {entry}"
            digest = hashlib.sha256(_canonical_evidence_bytes(raw)).hexdigest()
            entries.append(f"{relative}\0{digest}\n")
        return hashlib.sha256("".join(entries).encode("utf-8")).hexdigest(), None
    except OSError:
        return None, f"evidence path is unreadable: {entry}"


def _committed_directory_manifest(root: Path, entry: str, commit: str) -> tuple[list[dict[str, str]] | None, str | None]:
    """Read a deterministic directory manifest from an ancestor Git commit."""
    if not isinstance(commit, str) or not HEX40.fullmatch(commit):
        return None, "directory binding commit must be a full lowercase commit SHA"
    try:
        subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=root,
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"],
                                  cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if ancestor.returncode != 0:
            return None, "directory binding commit is not an ancestor of HEAD"
        result = subprocess.run(["git", "archive", "--format=tar", commit, entry],
                                cwd=root, check=True, capture_output=True)
        prefix = entry.rstrip("/") + "/"
        entries: list[str] = []
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
            members = archive.getmembers()
            for member in members:
                if not member.isfile():
                    continue
                path = member.name.replace("\\", "/")
                if not path.startswith(prefix):
                    continue
                relative = path[len(prefix):]
                if any(part.startswith(".") or part in DIRECTORY_DIGEST_IGNORED_NAMES for part in PurePosixPath(relative).parts) or relative.endswith(DIRECTORY_DIGEST_IGNORED_SUFFIXES):
                    continue
                stream = archive.extractfile(member)
                if stream is None:
                    return None, f"directory binding commit is unreadable: {commit}"
                blob = stream.read()
                digest = hashlib.sha256(_canonical_evidence_bytes(blob)).hexdigest()
                entries.append(f"{relative}\0{digest}\n")
        if not entries:
            return None, f"evidence directory is empty: {entry}"
        return [dict(path=line.split("\0", 1)[0], sha256=line.split("\0", 1)[1].rstrip("\n")) for line in sorted(entries)], None
    except (OSError, subprocess.CalledProcessError, UnicodeDecodeError):
        shallow = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=root, capture_output=True, text=True)
        if shallow.returncode == 0 and shallow.stdout.strip() == "true":
            return None, f"directory binding commit is unreadable in shallow clone: {commit}"
        return None, f"directory binding commit is unreadable: {commit}"


def _committed_file_digest(root: Path, entry: str, commit: str) -> tuple[str | None, str | None]:
    """Hash one file from a recorded ancestor commit, independent of the checkout."""
    if not isinstance(commit, str) or not HEX40.fullmatch(commit):
        return None, "file binding commit must be a full lowercase commit SHA"
    try:
        subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=root,
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        shallow = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=root,
                                 capture_output=True, text=True)
        if shallow.returncode == 0 and shallow.stdout.strip() == "true":
            return None, f"file binding commit is unreadable in shallow clone: {commit}"
        return None, f"file binding commit is unreadable: {commit}"
    ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"],
                              cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if ancestor.returncode != 0:
        return None, "file binding commit is not an ancestor of HEAD"
    try:
        result = subprocess.run(["git", "show", f"{commit}:{entry}"], cwd=root,
                                check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        return None, f"file binding path is unreadable at commit: {entry}"
    return hashlib.sha256(_canonical_evidence_bytes(result.stdout)).hexdigest(), None


def _validate_string_list(
    value: Any, label: str, *, allow_empty: bool
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    if not isinstance(value, list):
        return [], [f"{label} must be a list of strings"]
    if not allow_empty and not value:
        errors.append(f"{label} must not be empty")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        errors.append(f"{label} must contain only non-empty strings")
    elif len(value) != len(set(value)):
        errors.append(f"{label} must not contain duplicates")
    return [item for item in value if isinstance(item, str)], errors


def _validate_environment(value: Any, errors: list[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        errors.append("environment must be an object")
        return {}
    if set(value) != ENVIRONMENT_KEYS:
        errors.append("environment fields must be exactly " + ", ".join(sorted(ENVIRONMENT_KEYS)))
    checked = _utc_error(value.get("checked_at_utc"), "environment.checked_at_utc")
    if checked:
        errors.append(checked)
    free = value.get("free_physical_gib")
    if not _is_number(free) or not math.isfinite(float(free)) or float(free) < 0:
        errors.append("environment.free_physical_gib must be a non-negative number")
    commit = value.get("committed_percent")
    if (not _is_number(commit) or not math.isfinite(float(commit))
            or not 0 <= float(commit) <= 100):
        errors.append("environment.committed_percent must be between 0 and 100")
    os_name = value.get("os")
    if not isinstance(os_name, str) or not os_name.strip():
        errors.append("environment.os must be a non-empty string")
    return {key: value.get(key) for key in sorted(ENVIRONMENT_KEYS)}


def _validate_dependencies(value: Any, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        errors.append("open_dependencies must be a list")
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, row in enumerate(value):
        label = f"open_dependencies[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{label} must be an object")
            continue
        if set(row) != DEPENDENCY_KEYS:
            errors.append(
                f"{label} fields must be exactly " + ", ".join(sorted(DEPENDENCY_KEYS))
            )
        number = row.get("issue")
        if not _is_positive_int(number):
            errors.append(f"{label}.issue must be a positive integer")
        elif number in seen:
            errors.append(f"{label}.issue duplicates #{number}")
        else:
            seen.add(number)
        requirement = row.get("requirement")
        if not isinstance(requirement, str) or not REQUIREMENT_RE.fullmatch(requirement):
            errors.append(f"{label}.requirement must match MJ-REQ-NNN")
        state = row.get("state")
        if state not in ("OPEN", "CLOSED"):
            errors.append(f"{label}.state must be OPEN or CLOSED")
        affects, affect_errors = _validate_string_list(
            row.get("affects"), f"{label}.affects", allow_empty=False
        )
        errors.extend(affect_errors)
        normalized.append({
            "issue": number,
            "requirement": requirement,
            "state": state,
            "affects": affects,
        })
    return normalized


def _validate_checks(value: Any, errors: list[str]) -> list[dict[str, str]]:
    if not isinstance(value, list):
        errors.append("executed_checks must be a list")
        return []
    if not value:
        errors.append("executed_checks must record at least one executed check")
    normalized: list[dict[str, str]] = []
    for index, row in enumerate(value):
        label = f"executed_checks[{index}]"
        if not isinstance(row, dict) or set(row) != CHECK_KEYS:
            errors.append(f"{label} fields must be exactly command, result")
            continue
        command, result = row.get("command"), row.get("result")
        if not isinstance(command, str) or not command.strip():
            errors.append(f"{label}.command must be non-empty text")
        if not isinstance(result, str) or not result.strip():
            errors.append(f"{label}.result must be non-empty text")
        normalized.append({"command": command, "result": result})
    return normalized


def _validate_protected_receipts(
    root: Path, value: Any, errors: list[str]
) -> tuple[list[dict[str, str]], set[str], set[str]]:
    """Bind optional docs-only protected receipts by canonical bytes and safeguards."""
    if value is None:
        return [], set(), set()
    if not isinstance(value, list):
        errors.append("ledger.protected_receipts must be a list")
        return [], set(), set()
    normalized: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    seen_ids: set[str] = set()
    invalid_paths: set[str] = set()
    for index, row in enumerate(value):
        label = f"protected_receipts[{index}]"
        if not isinstance(row, dict) or set(row) != RECEIPT_KEYS:
            errors.append(f"{label} fields must be exactly path, sha256, evidence_id")
            if isinstance(row, dict) and isinstance(row.get("path"), str):
                invalid_paths.add(row["path"])
            continue
        row_errors_start = len(errors)
        path, digest, evidence_id = row.get("path"), row.get("sha256"), row.get("evidence_id")
        path_ok = isinstance(path, str) and path not in seen_paths
        if isinstance(path, str):
            if path in seen_paths:
                errors.append(f"{label}.path duplicates {path}")
                invalid_paths.add(path)
            seen_paths.add(path)
        problem = _evidence_error(root, path)
        if problem:
            errors.append(f"{label}.{problem}")
            path_ok = False
        digest_ok = isinstance(digest, str) and bool(re.fullmatch(r"[0-9a-f]{64}", digest))
        if not digest_ok:
            errors.append(f"{label}.sha256 must be a 64-character lowercase SHA-256")
        id_ok = isinstance(evidence_id, str) and bool(evidence_id.strip())
        if not id_ok:
            errors.append(f"{label}.evidence_id must be non-empty text")
        else:
            if evidence_id in seen_ids:
                errors.append(f"{label}.evidence_id duplicates {evidence_id}")
                id_ok = False
            seen_ids.add(evidence_id)
        if not (path_ok and digest_ok and id_ok):
            if isinstance(path, str):
                invalid_paths.add(path)
            continue
        target = root.joinpath(*PurePosixPath(path).parts)
        if not target.is_file():
            errors.append(f"{label}.path must name a receipt file: {path}")
            invalid_paths.add(path)
            continue
        try:
            raw = target.read_bytes()
        except OSError:
            errors.append(f"{label} receipt is unreadable: {path}")
            invalid_paths.add(path)
            continue
        canonical = _canonical_evidence_bytes(raw)
        actual = hashlib.sha256(canonical).hexdigest()
        if actual != digest:
            errors.append(f"{label}.sha256 does not match receipt bytes: {path}")
            invalid_paths.add(path)
            continue
        try:
            receipt = json.loads(
                canonical.decode("utf-8"), parse_constant=_reject_json_constant
            )
        except (UnicodeDecodeError, ValueError):
            errors.append(f"{label} receipt is not valid JSON: {path}")
            invalid_paths.add(path)
            continue
        if not isinstance(receipt, dict):
            errors.append(f"{label} receipt must be a JSON object: {path}")
            invalid_paths.add(path)
            continue
        checks = (
            (receipt.get("schema_version") == 1, f"{label} receipt schema_version must be 1"),
            (receipt.get("issue") == ISSUE, f"{label} receipt issue must be {ISSUE}"),
            (receipt.get("requirement") == REQUIREMENT_ID,
             f"{label} receipt requirement must be {REQUIREMENT_ID}"),
            (receipt.get("evidence_id") == evidence_id,
             f"{label} receipt evidence_id does not match the receipt bytes"),
            (receipt.get("local_docs_only") is True,
             f"{label} receipt must declare local_docs_only true"),
            (receipt.get("canonical_acceptance_changed") is False,
             f"{label} receipt must not change canonical acceptance"),
            (isinstance(receipt.get("issue_291_disposition"), str)
             and receipt["issue_291_disposition"].startswith("OPEN"),
             f"{label} receipt must keep issue #291 OPEN"),
        )
        for ok, message in checks:
            if not ok:
                errors.append(message)
        safety = receipt.get("safety")
        if (not isinstance(safety, dict)
                or safety.get("read_only_verification") is not True
                or safety.get("canonical_files_changed") is not False
                or safety.get("publication") is not False):
            errors.append(
                f"{label} receipt safety must declare read-only verification, "
                "no canonical file change and no publication"
            )
        if len(errors) != row_errors_start:
            invalid_paths.add(path)
        normalized.append({"path": path, "sha256": digest, "evidence_id": evidence_id})
    return normalized, seen_paths, invalid_paths


def _validate_evidence_bindings(
    root: Path, value: Any, errors: list[str]
) -> tuple[list[dict[str, str]], set[str], set[str]]:
    """Require exact SHA-256 bindings so stale or unbound evidence fails closed."""
    if not isinstance(value, list):
        errors.append("ledger.evidence_bindings must be a list")
        return [], set(), set()
    normalized: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    invalid_paths: set[str] = set()
    shallow_notes: list[str] = []
    for index, row in enumerate(value):
        label = f"evidence_bindings[{index}]"
        has_commit = isinstance(row, dict) and "commit" in row
        is_directory = has_commit and isinstance(row, dict) and "manifest" in row
        is_committed_file = has_commit and not is_directory
        expected_keys = (DIRECTORY_BINDING_KEYS if is_directory else
                         COMMITTED_FILE_BINDING_KEYS if is_committed_file else EVIDENCE_BINDING_KEYS)
        if not isinstance(row, dict) or set(row) != expected_keys:
            errors.append(f"{label} fields must be exactly path, sha256, commit for directories or path, sha256 for files")
            if isinstance(row, dict) and isinstance(row.get("path"), str):
                invalid_paths.add(row["path"])
            continue
        path, digest = row.get("path"), row.get("sha256")
        path_ok = isinstance(path, str) and path not in seen_paths
        if isinstance(path, str):
            if path in seen_paths:
                errors.append(f"{label}.path duplicates {path}")
                invalid_paths.add(path)
            seen_paths.add(path)
        else:
            errors.append(f"{label}.path must be a repository evidence path")
        problem = _evidence_error(root, path)
        if problem:
            errors.append(f"{label}.{problem}")
            path_ok = False
            if isinstance(path, str):
                invalid_paths.add(path)
        digest_ok = isinstance(digest, str) and bool(re.fullmatch(r"[0-9a-f]{64}", digest))
        if not digest_ok:
            errors.append(f"{label}.sha256 must be a 64-character lowercase SHA-256")
            if isinstance(path, str):
                invalid_paths.add(path)
        elif path_ok:
            if is_directory:
                manifest = row.get("manifest")
                manifest_problem = _validate_manifest(manifest, label)
                if manifest_problem:
                    errors.append(manifest_problem)
                    invalid_paths.add(path)
                    actual = None
                    digest_problem = None
                else:
                    actual = _manifest_digest(manifest)
                    committed, digest_problem = _committed_directory_manifest(root, path, row.get("commit"))
                    if digest_problem and "in shallow clone" in digest_problem:
                        shallow_notes.append(digest_problem)
                        digest_problem = None
                    elif committed is not None and committed != manifest:
                        digest_problem = f"directory binding manifest differs from commit: {path}"
            elif is_committed_file:
                actual, digest_problem = _committed_file_digest(root, path, row.get("commit"))
                if digest_problem and "in shallow clone" in digest_problem:
                    shallow_notes.append(digest_problem)
                    digest_problem = None
                    actual = digest
            else:
                actual, digest_problem = _evidence_digest(root, path)
            if digest_problem:
                errors.append(f"{label}.{digest_problem}")
                invalid_paths.add(path)
            elif actual != digest:
                errors.append(f"{label} evidence is stale: {path}")
                invalid_paths.add(path)
        normalized_row = {"path": path, "sha256": digest}
        if is_directory:
            normalized_row["commit"] = row.get("commit")
            normalized_row["manifest"] = row.get("manifest")
        elif is_committed_file:
            normalized_row["commit"] = row.get("commit")
        normalized.append(normalized_row)
    return normalized, seen_paths, invalid_paths, shallow_notes


def _validate_manifest(value: Any, label: str) -> str | None:
    if not isinstance(value, list) or not value:
        return f"{label}.manifest must be a non-empty list"
    paths = []
    for item in value:
        if (not isinstance(item, dict) or set(item) != {"path", "sha256"}
                or not isinstance(item.get("path"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256", "")))):
            return f"{label}.manifest entries must contain path and lowercase SHA-256"
        paths.append(item["path"])
    if paths != sorted(set(paths)) or any(PurePosixPath(p).is_absolute() or ".." in PurePosixPath(p).parts or "\\" in p for p in paths):
        return f"{label}.manifest paths must be unique sorted relative POSIX paths"
    return None


def _manifest_digest(manifest: list[dict[str, str]]) -> str:
    return hashlib.sha256("".join(f"{item['path']}\0{item['sha256']}\n" for item in manifest).encode("utf-8")).hexdigest()


def _validate_item(
    root: Path,
    raw: Any,
    expected_criterion: str,
    label: str,
    open_issue_ids: set[int],
    errors: list[str],
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        errors.append(f"{label} must be an object")
        return {
            "criterion": expected_criterion, "status": "NOT_RUN",
            "verification": "NOT_EXECUTED", "evidence": [],
            "gap": "invalid ledger item",
        }
    keys = set(raw)
    missing = ITEM_REQUIRED_KEYS - keys
    extra = keys - ITEM_REQUIRED_KEYS - ITEM_OPTIONAL_KEYS
    if missing:
        errors.append(f"{label} is missing fields: {', '.join(sorted(missing))}")
    if extra:
        errors.append(f"{label} has unknown fields: {', '.join(sorted(extra))}")
    criterion = raw.get("criterion")
    if criterion != expected_criterion:
        errors.append(f"{label}.criterion differs from the specification")
    status = raw.get("status")
    status_ok = isinstance(status, str) and status in STATUSES
    if not status_ok:
        errors.append(f"{label}.status must be one of {', '.join(STATUSES)}")
    verification = raw.get("verification")
    verification_ok = isinstance(verification, str) and verification in VERIFICATIONS
    if not verification_ok:
        errors.append(f"{label}.verification must be one of {', '.join(VERIFICATIONS)}")
    evidence_raw = raw.get("evidence")
    if not isinstance(evidence_raw, list) or any(not isinstance(e, str) for e in evidence_raw):
        errors.append(f"{label}.evidence must be a list of repository paths")
        evidence: list[str] = []
    else:
        evidence = list(evidence_raw)
        if len(evidence) != len(set(evidence)):
            errors.append(f"{label}.evidence must not contain duplicates")
        for entry in evidence:
            problem = _evidence_error(root, entry)
            if problem:
                errors.append(f"{label}.{problem}")
    gap = raw.get("gap")
    if gap is not None and (not isinstance(gap, str) or not gap.strip()):
        errors.append(f"{label}.gap must be non-empty text when present")
    blocked_by_raw = raw.get("blocked_by")
    blocked_by: list[int] = []
    if blocked_by_raw is not None:
        if (not isinstance(blocked_by_raw, list) or not blocked_by_raw
                or any(not _is_positive_int(n) for n in blocked_by_raw)):
            errors.append(f"{label}.blocked_by must be a non-empty list of issue numbers")
        elif len(blocked_by_raw) != len(set(blocked_by_raw)):
            errors.append(f"{label}.blocked_by must not contain duplicates")
        else:
            blocked_by = list(blocked_by_raw)
            for number in blocked_by:
                if number not in open_issue_ids:
                    errors.append(
                        f"{label}.blocked_by references #{number}, which is not an OPEN open_dependency"
                    )
    if status == "PASS":
        if gap is not None:
            errors.append(f"{label}.gap is not allowed for PASS")
        if blocked_by_raw is not None:
            errors.append(f"{label}.blocked_by is not allowed for PASS")
        if not evidence:
            errors.append(f"{label} PASS requires existing evidence paths")
    elif status in ("PARTIAL", "NOT_RUN", "BLOCKED"):
        if not gap or not isinstance(gap, str):
            errors.append(f"{label} {status} requires a non-empty gap")
    if status_ok and verification_ok:
        if verification not in ALLOWED_VERIFICATION[status]:
            errors.append(
                f"{label} {status} does not allow verification {verification}"
            )
    if status in ("PASS", "PARTIAL") and not evidence:
        errors.append(f"{label} {status} requires existing evidence paths")
    if status == "BLOCKED" and not blocked_by:
        errors.append(f"{label} BLOCKED requires blocked_by issues")
    if status in ("PASS", "NOT_RUN") and blocked_by_raw is not None:
        errors.append(f"{label} {status} must not include blocked_by")

    result: dict[str, Any] = {
        "criterion": expected_criterion if criterion != expected_criterion else criterion,
        "status": status if status_ok else "NOT_RUN",
        "verification": verification if verification_ok else "NOT_EXECUTED",
        "evidence": evidence,
    }
    if gap is not None:
        result["gap"] = gap
    if blocked_by_raw is not None:
        result["blocked_by"] = blocked_by
    return result


def _missing_item(expected_criterion: str) -> dict[str, Any]:
    return {
        "criterion": expected_criterion,
        "status": "NOT_RUN",
        "verification": "NOT_EXECUTED",
        "evidence": [],
        "gap": "readback item is missing",
    }


def _missing_phase(spec_phase: dict[str, Any]) -> dict[str, Any]:
    items = [_missing_item(expected) for expected in spec_phase["items"]]
    counts = Counter(item["status"] for item in items)
    return {
        "letter": spec_phase["letter"],
        "title": spec_phase["title"],
        "disposition": "NOT_RUN",
        "counts": {status: counts.get(status, 0) for status in STATUSES},
        "items": items,
    }


def _phase_disposition(items: list[dict[str, Any]]) -> str:
    statuses = {item.get("status") for item in items}
    if "BLOCKED" in statuses:
        return "BLOCKED"
    if "PARTIAL" in statuses:
        return "PARTIAL"
    if "NOT_RUN" in statuses:
        return "NOT_RUN"
    if statuses == {"PASS"}:
        return "PASS"
    return "NOT_RUN"


def _empty_report(errors: list[str]) -> dict[str, Any]:
    return {
        "valid": False,
        "complete": False,
        "errors": errors,
        "schema_version": 1,
        "requirement_id": REQUIREMENT_ID,
        "issue": ISSUE,
        "claim_scope": CLAIM_SCOPE,
        "summary": {
            "phase_count": 0,
            "criterion_count": 0,
            "counts": {status: 0 for status in STATUSES},
            "verification_counts": {name: 0 for name in VERIFICATIONS},
            "phase_dispositions": {},
        },
        "protected_receipts": [],
        "evidence_bindings": [],
        "phases": [],
    }


def validate_readback(
    root: Path, spec_rel: str = SPEC_PATH, ledger_rel: str = LEDGER_PATH
) -> dict[str, Any]:
    """Validate the checked-in phase readback and derive its dispositions."""
    root = Path(root).resolve()
    errors: list[str] = []
    spec_path = root / Path(*PurePosixPath(spec_rel).parts)
    try:
        spec_text = spec_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _empty_report([f"cannot read specification {spec_rel}"])
    try:
        spec_phases = parse_phases(spec_text)
    except ValueError as exc:
        return _empty_report([str(exc)])

    ledger_path = root / Path(*PurePosixPath(ledger_rel).parts)
    try:
        ledger = json.loads(
            ledger_path.read_text(encoding="utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (OSError, UnicodeDecodeError, ValueError):
        return _empty_report([f"cannot read or parse ledger {ledger_rel}"])
    if not isinstance(ledger, dict):
        return _empty_report(["ledger must be a JSON object"])

    keys = set(ledger)
    missing = TOP_KEYS - keys
    extra = keys - TOP_KEYS - OPTIONAL_TOP_KEYS
    if missing:
        errors.append("ledger is missing fields: " + ", ".join(sorted(missing)))
    if extra:
        errors.append("ledger has unknown fields: " + ", ".join(sorted(extra)))
    if ledger.get("schema_version") != 1:
        errors.append("ledger.schema_version must be 1")
    if ledger.get("requirement_id") != REQUIREMENT_ID:
        errors.append(f"ledger.requirement_id must be {REQUIREMENT_ID}")
    if ledger.get("issue") != ISSUE:
        errors.append(f"ledger.issue must be {ISSUE}")
    if ledger.get("claim_scope") != CLAIM_SCOPE:
        errors.append(f"ledger.claim_scope must be {CLAIM_SCOPE}")
    recorded_error = _utc_error(ledger.get("recorded_at_utc"), "ledger.recorded_at_utc")
    if recorded_error:
        errors.append(recorded_error)
    for name in ("tested_source_commit", "tested_source_tree"):
        value = ledger.get(name)
        if not isinstance(value, str) or not HEX40.fullmatch(value):
            errors.append(f"ledger.{name} must be a 40-character lowercase commit/tree SHA")
    if ledger.get("specification") != SPEC_PATH:
        errors.append(f"ledger.specification must be {SPEC_PATH}")
    environment = _validate_environment(ledger.get("environment"), errors)
    dependencies = _validate_dependencies(ledger.get("open_dependencies"), errors)
    checks = _validate_checks(ledger.get("executed_checks"), errors)
    protected_receipts, receipt_paths, invalid_receipt_paths = _validate_protected_receipts(
        root, ledger.get("protected_receipts"), errors
    )
    evidence_bindings, binding_paths, invalid_binding_paths, shallow_notes = _validate_evidence_bindings(
        root, ledger.get("evidence_bindings"), errors
    )
    open_issue_ids = {
        row["issue"] for row in dependencies
        if _is_positive_int(row.get("issue")) and row.get("state") == "OPEN"
    }

    raw_phases = ledger.get("phases")
    if not isinstance(raw_phases, list):
        errors.append("ledger.phases must be a list")
        raw_phases = []
    if len(raw_phases) != len(spec_phases):
        errors.append(
            f"ledger must contain exactly {len(spec_phases)} phases; found {len(raw_phases)}"
        )
    derived_phases: list[dict[str, Any]] = []
    phase_error_flags: list[bool] = []
    item_error_flags: list[list[bool]] = []
    for index, spec_phase in enumerate(spec_phases):
        letter = spec_phase["letter"]
        raw_phase = raw_phases[index] if index < len(raw_phases) else None
        phase_label = f"phase {letter}"
        if not isinstance(raw_phase, dict):
            errors.append(f"{phase_label} is missing or not an object")
            placeholder = _missing_phase(spec_phase)
            derived_phases.append(placeholder)
            phase_error_flags.append(False)
            item_error_flags.append([False] * len(placeholder["items"]))
            continue
        phase_errors_start = len(errors)
        if set(raw_phase) != PHASE_KEYS:
            errors.append(
                f"{phase_label} fields must be exactly " + ", ".join(sorted(PHASE_KEYS))
            )
        if raw_phase.get("letter") != letter:
            errors.append(f"{phase_label} letter differs from the specification")
        if raw_phase.get("title") != spec_phase["title"]:
            errors.append(f"{phase_label} title differs from the specification")
        raw_items = raw_phase.get("items")
        if not isinstance(raw_items, list):
            errors.append(f"{phase_label}.items must be a list")
            placeholder = _missing_phase(spec_phase)
            derived_phases.append(placeholder)
            phase_error_flags.append(True)
            item_error_flags.append([False] * len(placeholder["items"]))
            continue
        if len(raw_items) != len(spec_phase["items"]):
            errors.append(
                f"{phase_label} must contain exactly {len(spec_phase['items'])} criteria; "
                f"found {len(raw_items)}"
            )
        derived_items: list[dict[str, Any]] = []
        derived_item_errors: list[bool] = []
        for item_index, expected in enumerate(spec_phase["items"]):
            raw_item = raw_items[item_index] if item_index < len(raw_items) else None
            item_label = f"{phase_label} item {item_index + 1} ({expected})"
            if raw_item is None:
                errors.append(f"{item_label} is missing")
                derived_items.append(_missing_item(expected))
                derived_item_errors.append(False)
                continue
            item_errors_start = len(errors)
            derived_items.append(_validate_item(
                root, raw_item, expected, item_label, open_issue_ids, errors
            ))
            derived_item_errors.append(len(errors) != item_errors_start)
        counts = Counter(item["status"] for item in derived_items)
        disposition = _phase_disposition(derived_items)
        phase_had_error = len(errors) != phase_errors_start
        if phase_had_error:
            disposition = "NOT_RUN"
        derived_phases.append({
            "letter": letter,
            "title": spec_phase["title"],
            "disposition": disposition,
            "counts": {status: counts.get(status, 0) for status in STATUSES},
            "items": derived_items,
        })
        phase_error_flags.append(phase_had_error)
        item_error_flags.append(derived_item_errors)

    cited_evidence = {
        path
        for phase in derived_phases
        for item in phase["items"]
        for path in item["evidence"]
    }
    unbound_paths = cited_evidence - binding_paths
    invalid_evidence_paths = (
        set(invalid_binding_paths) | set(invalid_receipt_paths) | set(unbound_paths)
    )
    for path in sorted(receipt_paths):
        if path not in cited_evidence:
            errors.append(f"protected receipt is not cited by any readback item: {path}")
    for path in sorted(unbound_paths):
        errors.append(f"evidence path is unbound: {path}")
    for path in sorted(binding_paths - cited_evidence):
        errors.append(f"evidence binding is not cited by any readback item: {path}")
    for phase_index, phase in enumerate(derived_phases):
        flags = item_error_flags[phase_index]
        for item_index, item in enumerate(phase["items"]):
            if item["status"] != "PASS":
                continue
            bad_binding = any(
                path in invalid_evidence_paths for path in item["evidence"]
            )
            if bad_binding or flags[item_index]:
                item["status"] = "NOT_RUN"
                item["verification"] = "NOT_EXECUTED"
                if not item.get("gap"):
                    item["gap"] = "evidence binding is invalid or item validation failed"
        counts = Counter(item["status"] for item in phase["items"])
        phase["counts"] = {status: counts.get(status, 0) for status in STATUSES}
        phase["disposition"] = (
            "NOT_RUN"
            if phase_error_flags[phase_index]
            else _phase_disposition(phase["items"])
        )
    status_counts = Counter(
        item["status"] for phase in derived_phases for item in phase["items"]
    )
    verification_counts = Counter(
        item["verification"] for phase in derived_phases for item in phase["items"]
    )
    phase_counts = Counter(phase["disposition"] for phase in derived_phases)
    total_items = sum(len(phase["items"]) for phase in derived_phases)
    complete = bool(
        not errors and total_items == sum(len(p["items"]) for p in spec_phases)
        and status_counts.get("PASS", 0) == total_items
        and all(phase["disposition"] == "PASS" for phase in derived_phases)
    )
    report: dict[str, Any] = {
        "valid": not errors,
        "complete": complete,
        "errors": errors,
        "schema_version": 1,
        "requirement_id": REQUIREMENT_ID,
        "issue": ISSUE,
        "claim_scope": CLAIM_SCOPE,
        "recorded_at_utc": ledger.get("recorded_at_utc"),
        "tested_source_commit": ledger.get("tested_source_commit"),
        "tested_source_tree": ledger.get("tested_source_tree"),
        "specification": ledger.get("specification"),
        "environment": environment,
        "open_dependencies": dependencies,
        "executed_checks": checks,
        "protected_receipts": protected_receipts,
        "evidence_bindings": evidence_bindings,
        "notes": shallow_notes,
        "summary": {
            "phase_count": len(derived_phases),
            "criterion_count": total_items,
            "counts": {status: status_counts.get(status, 0) for status in STATUSES},
            "verification_counts": {
                name: verification_counts.get(name, 0) for name in VERIFICATIONS
            },
            "phase_dispositions": {
                status: phase_counts.get(status, 0) for status in STATUSES
            },
        },
        "phases": derived_phases,
    }
    return report


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def render_markdown(report: dict[str, Any]) -> str:
    """Render a validated readback report as deterministic Markdown."""
    summary = report["summary"]
    counts = summary["counts"]
    phase_counts = summary["phase_dispositions"]
    environment = report.get("environment", {})
    lines = [
        "# MJ-REQ-290 (#291) implementation phase readback",
        "",
        f"- Claim scope: `{report['claim_scope']}`",
        f"- Requirement / issue: `{report['requirement_id']}` / #{report['issue']} (stays open)",
        f"- Tested source commit: `{report['tested_source_commit']}`",
        f"- Tested source tree: `{report['tested_source_tree']}`",
        f"- Recorded at (UTC): `{report['recorded_at_utc']}`",
        f"- Specification: `{report['specification']}`",
        (
            f"- Environment: {_cell(environment.get('os'))}; free physical "
            f"{_cell(environment.get('free_physical_gib'))} GiB; committed "
            f"{_cell(environment.get('committed_percent'))}% at "
            f"`{environment.get('checked_at_utc')}`"
        ),
        "",
        "> Readback only: this is not canonical acceptance, independent review, "
        "closure authorization, merge approval or publication. Canonical planning "
        "matrices are not modified. PASS requires a locally executed check on the "
        "readback source; recorded or source-only evidence cannot be PASS.",
        "",
        "## Summary",
        "",
        f"- Phases: {summary['phase_count']}; criteria: {summary['criterion_count']}",
        f"- Criteria: PASS={counts['PASS']}, PARTIAL={counts['PARTIAL']}, "
        f"NOT_RUN={counts['NOT_RUN']}, BLOCKED={counts['BLOCKED']}",
        f"- Phase dispositions: PASS={phase_counts['PASS']}, PARTIAL={phase_counts['PARTIAL']}, "
        f"NOT_RUN={phase_counts['NOT_RUN']}, BLOCKED={phase_counts['BLOCKED']}",
        f"- Evidence bindings: {len(report.get('evidence_bindings', []))} exact SHA-256 "
        "file/directory bindings",
        "",
        "## Open dependencies",
        "",
    ]
    if report["open_dependencies"]:
        lines.extend([
            "| Issue | Requirement | State | Affects |",
            "| --- | --- | --- | --- |",
        ])
        for dependency in report["open_dependencies"]:
            lines.append(
                f"| #{dependency['issue']} | {_cell(dependency['requirement'])} | "
                f"{_cell(dependency['state'])} | {_cell(', '.join(dependency['affects']))} |"
            )
    else:
        lines.append("None recorded.")
    lines.extend(["", "## Protected receipts", ""])
    if report.get("protected_receipts"):
        lines.extend([
            "| Evidence ID | Path | SHA-256 |",
            "| --- | --- | --- |",
        ])
        for receipt in report["protected_receipts"]:
            lines.append(
                f"| {_cell(receipt['evidence_id'])} | `{_cell(receipt['path'])}` | "
                f"`{_cell(receipt['sha256'])}` |"
            )
    else:
        lines.append("None recorded.")
    lines.extend(["", "## Executed checks", ""])
    if report["executed_checks"]:
        lines.extend(["| Command | Result |", "| --- | --- |"])
        for check in report["executed_checks"]:
            lines.append(
                f"| `{_cell(check['command'])}` | {_cell(check['result'])} |"
            )
    else:
        lines.append("None recorded.")
    lines.extend(["", "## Phases", ""])
    for phase in report["phases"]:
        lines.extend([
            f"### Phase {phase['letter']} - {phase['title']} ({phase['disposition']})",
            "",
            "| Criterion | Status | Verification | Evidence | Gap / blocked by |",
            "| --- | --- | --- | --- | --- |",
        ])
        for item in phase["items"]:
            evidence = ", ".join(f"`{_cell(path)}`" for path in item["evidence"]) or "-"
            gap_parts: list[str] = []
            if item.get("gap"):
                gap_parts.append(_cell(item["gap"]))
            if item.get("blocked_by"):
                gap_parts.append(
                    "blocked_by: " + ", ".join(f"#{n}" for n in item["blocked_by"])
                )
            gap = "; ".join(gap_parts) or "-"
            lines.append(
                f"| {_cell(item['criterion'])} | {item['status']} | "
                f"{item['verification']} | {evidence} | {gap} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate and render the read-only MJ-REQ-290 phase readback."
    )
    parser.add_argument("--root", type=Path, default=ROOT,
                        help="Repository root to read from (read-only).")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--check", action="store_true",
                        help="Print a one-line validation result and exit nonzero on errors.")
    parser.add_argument("--require-complete", action="store_true",
                        help="Exit 2 while any criterion remains non-PASS.")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict", newline="\n")
    report = validate_readback(args.root)
    if not report["valid"]:
        print("Phase readback validation: FAIL")
        for error in report["errors"]:
            print(f"- {error}")
        return 1
    if args.check:
        counts = report["summary"]["counts"]
        print(
            "Phase readback validation: PASS "
            f"({report['summary']['phase_count']} phases, "
            f"{report['summary']['criterion_count']} criteria; "
            f"PASS={counts['PASS']} PARTIAL={counts['PARTIAL']} "
            f"NOT_RUN={counts['NOT_RUN']} BLOCKED={counts['BLOCKED']})"
        )
        for note in report.get("notes", []):
            print(f"- Note: {note}")
        if args.require_complete and not report["complete"]:
            print("Phase readback incomplete: criteria remain non-PASS")
            return 2
        return 0
    if args.format == "json":
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render_markdown(report), end="")
        for note in report.get("notes", []):
            print(f"Note: {note}", file=sys.stderr)
    if args.require_complete and not report["complete"]:
        print("Phase readback incomplete: criteria remain non-PASS", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
