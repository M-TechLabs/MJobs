"""Back up quiescent local data and restore only into a fresh Compose project."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from cli.private_arguments import PrivateArgumentParser
from packages.persistence import models
from packages.persistence.store import Store
from services.applications.browser_profiles import validate_browser_profile_name
from services.applications.configuration import (
    MINIMUM_MATCH_SETTING_NAME,
    configured_submission_policy,
)
from services.credentials.vault import CredentialCipher, CredentialConfigurationError

PROJECT = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ROOT = Path(__file__).resolve().parents[1]


class BackupError(ValueError):
    """An archive, Docker operation, or recovery precondition failed."""


WRITERS = ("api", "worker", "source-worker", "document-worker", "ai-worker", "migrate",
           "scheduler", "company-discovery-worker")
MAX_CAPTURED_STDOUT_BYTES = 2 * 1024 * 1024
_OUTPUT_CHUNK_BYTES = 64 * 1024
MAX_COMPOSE_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_RUNTIME_SNAPSHOT_BYTES = 16 * 1024
MAX_RECEIPT_SNAPSHOT_BYTES = 2 * 1024 * 1024
RECEIPT_PATH = "mock/receipts.json"
CONFIGURATION_FILES = frozenset((
    "configuration/compose.yml",
    "configuration/runtime.json",
))
PRIVATE_RETENTION_PATH = "configuration/retention.json"
MAX_RETENTION_CONFIGURATION_BYTES = 16 * 1024
RUNTIME_SETTING_BOUNDS = {
    "MJOBS_SOURCE_COLLECTION_CONCURRENCY": (1, 4),
    "MJOBS_COMPANY_DISCOVERY_CONCURRENCY": (1, 2),
    "MJOBS_AI_CONCURRENCY": (1, 2),
    "MJOBS_DOCUMENT_GENERATION_CONCURRENCY": (1, 2),
    "MJOBS_APPLICATION_AUTOMATION_CONCURRENCY": (1, 2),
    "MJOBS_TRANSIENT_RETENTION_INTERVAL_SECONDS": (300, 2_592_000),
}
RUNTIME_SETTING_NAMES = frozenset((
    "MJOBS_OPERATION_MODE",
    "MJOBS_COMPOSE_MOCK",
    *RUNTIME_SETTING_BOUNDS.keys(),
))
SUBMISSION_SETTING_NAMES = frozenset((
    "MJOBS_SUBMISSION_HOURLY_LIMIT", "MJOBS_SUBMISSION_DAILY_LIMIT",
    "MJOBS_SUBMISSION_COMPANY_LIMIT",
))
RUNTIME_SETTING_NAMES_V2 = RUNTIME_SETTING_NAMES | SUBMISSION_SETTING_NAMES
RUNTIME_SETTING_NAMES_V3 = RUNTIME_SETTING_NAMES_V2 | frozenset((
    "MJOBS_BROWSER_PROFILE", "MJOBS_NOTIFICATIONS_ENABLED", "MJOBS_WORKER_LOG_LEVEL",
))
RUNTIME_SETTING_NAMES_V4 = RUNTIME_SETTING_NAMES_V3 | frozenset((MINIMUM_MATCH_SETTING_NAME,))
RUNTIME_SETTING_NAMES_BY_VERSION = {
    1: RUNTIME_SETTING_NAMES,
    2: RUNTIME_SETTING_NAMES_V2,
    3: RUNTIME_SETTING_NAMES_V3,
    4: RUNTIME_SETTING_NAMES_V4,
}
WORKER_LOG_LEVELS = frozenset(("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"))


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def require_stopped_writers(states: dict[str, str]) -> None:
    """Require a quiescent application before pairing a dump with document files."""
    if states.get("postgres") != "running":
        raise BackupError("PostgreSQL must be running for a logical backup")
    for service in WRITERS:
        if states.get(service) not in ("exited", "created"):
            raise BackupError(f"Stop {service} before backing up the database and documents")


def _require_quiescent(states: dict[str, str], mode: str) -> None:
    require_stopped_writers(states)
    if mode == "FIXTURE" and states.get("mock") not in ("exited", "created"):
        raise BackupError("Stop mock before backing up fixture receipts")


def _required_receipt_ids(project: str, environment: dict[str, str]) -> set[str]:
    raw = _sql(project, "SELECT COALESCE(json_agg(id)::text, '[]') FROM applications "
               "WHERE target='MOCK' AND state='CONFIRMED'",
               environment)
    try:
        values = json.loads(raw, object_pairs_hook=_unique_json_object)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError()
        return set(values)
    except (ValueError, TypeError):
        raise BackupError("Fixture receipt history could not be validated") from None


def _read_receipts(path: Path) -> dict:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_RECEIPT_SNAPSHOT_BYTES:
        raise BackupError("Fixture receipt snapshot is missing, unsafe or exceeds its size limit")
    try:
        receipts = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
        if not isinstance(receipts, dict):
            raise ValueError()
        fields = {"application_id", "requisition", "receipt", "timestamp", "confirmation_url",
                  "confirmation_text", "reference_number", "submission_count"}
        for identity, row in receipts.items():
            if (not isinstance(identity, str) or not identity or len(identity) > 128
                    or not isinstance(row, dict) or set(row) != fields
                    or row["application_id"] != identity
                    or type(row["submission_count"]) is not int or row["submission_count"] != 1
                    or any(not isinstance(row[key], str) or not row[key] or len(row[key]) > 8192
                           for key in fields - {"submission_count"})):
                raise ValueError()
        return receipts
    except (UnicodeError, ValueError, TypeError):
        raise BackupError("Fixture receipt snapshot is invalid") from None


def require_empty_target(project: str, source_project: str, containers: list[str], volumes: list[str]) -> None:
    if not PROJECT.fullmatch(project) or project == source_project:
        raise BackupError("Restore requires a distinct, valid target project name")
    if containers or any(name.startswith(project + "_") for name in volumes):
        raise BackupError("Target project or its data volumes already exists; choose a fresh project")


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate_runtime_configuration(snapshot: object, operation_mode: str) -> None:
    if (operation_mode not in ("PERSONAL", "FIXTURE")
            or not isinstance(snapshot, dict)
            or set(snapshot) != {"schema_version", "operation_mode", "settings"}):
        raise BackupError("Backup runtime configuration is invalid")
    if (type(snapshot.get("schema_version")) is not int
            or snapshot.get("schema_version") not in RUNTIME_SETTING_NAMES_BY_VERSION
            or snapshot.get("operation_mode") != operation_mode):
        raise BackupError("Backup runtime configuration does not match its workspace mode")
    settings = snapshot.get("settings")
    expected_names = RUNTIME_SETTING_NAMES_BY_VERSION[snapshot["schema_version"]]
    if not isinstance(settings, dict) or set(settings) != expected_names:
        raise BackupError("Backup runtime configuration contains unsupported settings")
    if settings["MJOBS_OPERATION_MODE"] != operation_mode:
        raise BackupError("Backup runtime configuration does not match its workspace mode")
    expected_mock = "1" if operation_mode == "FIXTURE" else "0"
    if settings["MJOBS_COMPOSE_MOCK"] != expected_mock:
        raise BackupError("Backup runtime configuration has an invalid mock mode")
    for name, (minimum, maximum) in RUNTIME_SETTING_BOUNDS.items():
        value = settings[name]
        if (not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,6}", value)
                or not minimum <= int(value) <= maximum):
            raise BackupError("Backup runtime configuration contains an invalid setting")
    if snapshot["schema_version"] >= 2:
        try:
            configured_submission_policy(settings)
        except ValueError:
            raise BackupError("Backup runtime configuration contains an invalid setting") from None
    if snapshot["schema_version"] >= 3:
        try:
            validate_browser_profile_name(settings["MJOBS_BROWSER_PROFILE"])
            if settings["MJOBS_NOTIFICATIONS_ENABLED"] not in ("0", "1"):
                raise ValueError()
            # Match workers.main startup: surrounding whitespace and case are
            # normalized for validation, while preserving the captured value.
            log_level = settings["MJOBS_WORKER_LOG_LEVEL"]
            if not isinstance(log_level, str) or log_level.strip().upper() not in WORKER_LOG_LEVELS:
                raise ValueError()
        except (TypeError, ValueError):
            raise BackupError("Backup runtime configuration contains an invalid setting") from None


def _runtime_configuration_snapshot(container: str, operation_mode: str) -> dict:
    """Capture only fixed, bounded non-secret settings from the API container."""
    raw = _run(["docker", "inspect", "--format", '{{json .Config.Env}}', container],
               action="Inspect API runtime configuration")
    try:
        entries = json.loads(raw.decode("utf-8"))
        if not isinstance(entries, list) or any(not isinstance(item, str) for item in entries):
            raise ValueError("invalid environment shape")
        environment: dict[str, str] = {}
        for item in entries:
            if "=" not in item:
                # Compose emits a bare name for an environment pass-through whose
                # host value is unset. It carries no value and cannot satisfy an
                # allowlisted setting, so ignore it; a bare allowlisted name is
                # still an invalid shape and fails closed.
                if not ENVIRONMENT_NAME.fullmatch(item) or item in RUNTIME_SETTING_NAMES_V4:
                    raise ValueError("invalid environment shape")
                continue
            name, value = item.split("=", 1)
            if name in RUNTIME_SETTING_NAMES_V4:
                if name in environment:
                    raise ValueError("duplicate allowlisted setting")
                environment[name] = value
    except (UnicodeError, json.JSONDecodeError, ValueError):
        raise BackupError("API runtime configuration could not be safely captured") from None
    # Keep the original v1/v2/v3 projections for containers without the score
    # setting. Its presence selects v4 even when invalid; selected versions
    # require every setting, without invented defaults.
    version = (4 if MINIMUM_MATCH_SETTING_NAME in environment
               else 3 if "MJOBS_BROWSER_PROFILE" in environment
               else 2 if SUBMISSION_SETTING_NAMES.intersection(environment) else 1)
    snapshot = {
        "schema_version": version,
        "operation_mode": operation_mode,
        "settings": {name: value for name, value in environment.items()
                     if name in RUNTIME_SETTING_NAMES_BY_VERSION[version]},
    }
    _validate_runtime_configuration(snapshot, operation_mode)
    return snapshot


def _read_runtime_configuration(path: Path, operation_mode: str) -> dict:
    if path.stat().st_size > MAX_RUNTIME_SNAPSHOT_BYTES:
        raise BackupError("Backup runtime configuration exceeds its size limit")
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"),
                              object_pairs_hook=_unique_json_object)
    except (UnicodeError, ValueError):
        raise BackupError("Backup runtime configuration is not valid JSON") from None
    _validate_runtime_configuration(snapshot, operation_mode)
    return snapshot


def _validate_retention_configuration(raw: str) -> dict:
    """Validate archived container POSIX syntax, never host/runtime eligibility."""
    from services.privacy.transient_retention import _PROTECTED_COMPONENTS, _valid_rule

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def absolute(value):
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError()
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError()
        return path

    try:
        if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > MAX_RETENTION_CONFIGURATION_BYTES:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=unique)
        required = {"configured_root", "allowed_roots", "rules", "summary_path"}
        if not isinstance(value, dict) or not required <= set(value) or set(value) - required - {"dry_run", "prune_enabled"}:
            raise ValueError()
        root = absolute(value["configured_root"])
        allowed = value["allowed_roots"]
        if not isinstance(allowed, list) or not allowed or any(absolute(item) != root for item in allowed):
            raise ValueError()
        summary = absolute(value["summary_path"])
        relative_summary = summary.relative_to(root)
        if summary == root or any(part.casefold() in _PROTECTED_COMPONENTS for part in relative_summary.parts):
            raise ValueError()
        rules = value["rules"]
        if not isinstance(rules, list) or not rules:
            raise ValueError()
        identities, roots = set(), set()
        for rule in rules:
            validated = _valid_rule(rule)
            if validated is None:
                raise ValueError()
            identity, _, relative, _, _ = validated
            if identity in identities or relative.casefold() in roots:
                raise ValueError()
            identities.add(identity); roots.add(relative.casefold())
            if summary.is_relative_to(root / relative):
                raise ValueError()
        if any(type(value.get(name, default)) is not bool
               for name, default in (("dry_run", True), ("prune_enabled", False))):
            raise ValueError()
        return value
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise BackupError("Private retention configuration is missing or invalid") from None


def _retention_configuration_snapshot(container: str) -> dict:
    raw = _run(["docker", "inspect", "--format", '{{json .Config.Env}}', container],
               action="Inspect opted-in private retention configuration")
    try:
        entries = json.loads(raw.decode("utf-8"))
        if not isinstance(entries, list) or any(not isinstance(item, str) for item in entries):
            raise ValueError()
        values = []
        for item in entries:
            if "=" not in item:
                if (not ENVIRONMENT_NAME.fullmatch(item)
                        or item in RUNTIME_SETTING_NAMES_V4
                        or item == "MJOBS_TRANSIENT_RETENTION_CONFIG"):
                    raise ValueError()
                continue
            name, value = item.split("=", 1)
            if name == "MJOBS_TRANSIENT_RETENTION_CONFIG":
                values.append(value)
        if len(values) != 1:
            raise ValueError()
        return _validate_retention_configuration(values[0])
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise BackupError("Private retention configuration is missing or invalid") from None


def _require_private_configuration_archive(path: Path, *, complete: bool = False) -> None:
    from cli.migration_precondition import (
        MigrationRefused,
        require_private_archive,
        require_private_parent,
    )
    try:
        (require_private_archive if complete else require_private_parent)(path)
    except (MigrationRefused, OSError):
        raise BackupError("Opted-in retention configuration requires a private owned archive") from None


_PRIVATE_ARTIFACT_ERROR = "Backup artifact permissions could not be restricted"


def _private_storage():
    from services.documents import private_storage
    return private_storage


def _restrict_private_artifact_directory(path: Path) -> None:
    """Restrict one backup artifact directory before any artifact bytes land."""
    if os.name == "nt":
        try:
            storage = _private_storage()
            storage.restrict_directory_path_to_current_user(path)
            storage.require_private_directory(path)
        except Exception:
            raise BackupError(_PRIVATE_ARTIFACT_ERROR) from None
        return
    flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        descriptor = os.open(path, flags)
        try:
            os.fchmod(descriptor, 0o700)
            if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o700:
                raise BackupError(_PRIVATE_ARTIFACT_ERROR)
        finally:
            os.close(descriptor)
    except BackupError:
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        raise BackupError(_PRIVATE_ARTIFACT_ERROR) from None


def _create_private_artifact_directory(path: Path) -> None:
    """Create a new backup artifact directory owner-only from the start."""
    if os.name == "nt":
        try:
            _private_storage().create_private_directory(path, create_only=True)
        except Exception:
            raise BackupError(_PRIVATE_ARTIFACT_ERROR) from None
        return
    path.mkdir(mode=0o700)
    _restrict_private_artifact_directory(path)


def _open_private_binary(path: Path):
    """Create a new binary artifact file with owner-only access on every platform."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        if os.name == "posix" and callable(getattr(os, "fchmod", None)):
            os.fchmod(descriptor, 0o600)
            if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
                raise BackupError(_PRIVATE_ARTIFACT_ERROR)
        elif os.name == "nt":
            try:
                _private_storage().restrict_file_descriptor_to_current_user(descriptor)
            except Exception:
                raise BackupError(_PRIVATE_ARTIFACT_ERROR) from None
        return os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        raise


def _restrict_private_artifact_tree(root: Path) -> None:
    """Enforce owner-only access on backup/restore artifacts on every platform.

    POSIX modes are 0o700 for directories and 0o600 for single-link regular
    files. Windows DACLs grant the current user, with no broad trustees on
    files and an inherited owner/SYSTEM/Administrators DACL on directories.
    Refuses symlinks, reparse points, multi-link regular files, and special
    filesystem nodes.
    """
    error = _PRIVATE_ARTIFACT_ERROR
    if _has_link_ancestor(root) or not root.is_dir():
        raise BackupError(error)
    if os.name == "nt":
        directories: list[Path] = []
        files: list[Path] = []
        try:
            root_info = os.lstat(root)
            if (not stat.S_ISDIR(root_info.st_mode)
                    or getattr(root_info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                raise BackupError(error)
            directories.append(root)
            for directory, children, names in os.walk(
                    root, topdown=True, followlinks=False, onerror=_inventory_error):
                for name in children + names:
                    path = Path(directory) / name
                    info = os.lstat(path)
                    if (_is_reparse_point(path)
                            or getattr(info, "st_file_attributes", 0)
                            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                        raise BackupError(error)
                    if stat.S_ISDIR(info.st_mode):
                        directories.append(path)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        files.append(path)
                    else:
                        raise BackupError(error)
        except BackupError:
            raise
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            raise BackupError(error) from None
        try:
            storage = _private_storage()
            for directory in directories:
                storage.restrict_directory_path_to_current_user(directory)
                storage.require_private_directory(directory)
            for path in files:
                flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NOFOLLOW", 0))
                descriptor = os.open(path, flags)
                try:
                    before = os.lstat(path)
                    opened = os.fstat(descriptor)
                    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                            or (opened.st_dev, opened.st_ino)
                            != (before.st_dev, before.st_ino)):
                        raise BackupError(error)
                    storage.restrict_file_descriptor_to_current_user(descriptor)
                    import msvcrt
                    if storage.file_handle_acl_verdict(
                            msvcrt.get_osfhandle(descriptor)) != "private":
                        raise BackupError(error)
                finally:
                    os.close(descriptor)
        except BackupError:
            raise
        except Exception:
            raise BackupError(error) from None
        return
    if (os.open not in getattr(os, "supports_dir_fd", ())
            or os.listdir not in getattr(os, "supports_fd", ())
            or not callable(getattr(os, "fchmod", None))
            or not callable(getattr(os, "fstat", None))
            or any(not getattr(os, flag, 0)
                   for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY"))):
        raise BackupError(error)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)

    def visit(directory_fd: int) -> None:
        metadata = os.fstat(directory_fd)
        if not stat.S_ISDIR(metadata.st_mode):
            raise BackupError(error)
        for name in sorted(os.listdir(directory_fd)):
            if name in ("", ".", "..") or any(character in name for character in ("/", "\\", ":")):
                raise BackupError(error)
            child = os.open(name, flags, dir_fd=directory_fd)
            try:
                child_meta = os.fstat(child)
                if stat.S_ISDIR(child_meta.st_mode):
                    visit(child)
                elif stat.S_ISREG(child_meta.st_mode) and child_meta.st_nlink == 1:
                    os.fchmod(child, 0o600)
                    checked = os.fstat(child)
                    if (not stat.S_ISREG(checked.st_mode) or checked.st_nlink != 1
                            or stat.S_IMODE(checked.st_mode) != 0o600):
                        raise BackupError(error)
                else:
                    raise BackupError(error)
            finally:
                os.close(child)
        os.fchmod(directory_fd, 0o700)
        checked = os.fstat(directory_fd)
        if not stat.S_ISDIR(checked.st_mode) or stat.S_IMODE(checked.st_mode) != 0o700:
            raise BackupError(error)

    try:
        root_fd = os.open(root, flags | os.O_DIRECTORY)
        try:
            visit(root_fd)
        finally:
            os.close(root_fd)
    except BackupError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, NotImplementedError, RecursionError):
        raise BackupError(error) from None


def _is_reparse_point(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _has_link_ancestor(path: Path) -> bool:
    # Inspect the original spelling before resolve() erases junction ancestors.
    original = path.absolute()
    return any(_is_reparse_point(part) for part in (original, *original.parents))


def _inventory_error(_error: OSError) -> None:
    raise BackupError("Backup inventory could not be read") from None


def verify_backup(archive: Path) -> dict:
    if _has_link_ancestor(archive):
        raise BackupError("Backup directory is a symbolic link")
    archive = archive.resolve()
    if not archive.is_dir():
        raise BackupError("Backup directory is missing or is a symbolic link")
    if _is_reparse_point(archive / "documents") or not (archive / "documents").is_dir():
        raise BackupError("Backup document directory is missing or unsafe")
    manifest_path = archive / "manifest.json"
    if _is_reparse_point(manifest_path) or not manifest_path.is_file():
        raise BackupError("Backup manifest is missing or is a symbolic link")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
    except (UnicodeError, ValueError):
        raise BackupError("Backup manifest is not valid JSON") from None
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest.get("schema_version") not in (1, 2, 3)):
        raise BackupError("Unsupported backup manifest version")
    schema_version = manifest["schema_version"]
    if not PROJECT.fullmatch(str(manifest.get("source_project", ""))):
        raise BackupError("Backup source project is invalid")
    if manifest.get("operation_mode") not in ("PERSONAL", "FIXTURE"):
        raise BackupError("Backup operation mode is invalid")
    if not isinstance(manifest.get("alembic_revision"), str) or not manifest["alembic_revision"]:
        raise BackupError("Backup migration revision is missing")
    if not SHA256.fullmatch(str(manifest.get("compose_sha256", ""))):
        raise BackupError("Backup Compose hash is invalid")
    files = manifest.get("files")
    if not isinstance(files, dict) or "database.dump" not in files:
        raise BackupError("Backup database dump is missing from manifest")
    if PRIVATE_RETENTION_PATH in files:
        _require_private_configuration_archive(archive, complete=True)
    for name, expected in files.items():
        allowed = (isinstance(name, str)
                   and (name == "database.dump" or name.startswith("documents/")
                        or (schema_version >= 2 and name in CONFIGURATION_FILES | {PRIVATE_RETENTION_PATH})
                        or (schema_version == 3 and name == RECEIPT_PATH)))
        if not allowed:
            raise BackupError("Backup manifest contains an invalid path")
        parts = name.split("/")
        if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
            raise BackupError("Backup manifest contains an unsafe path")
        if not SHA256.fullmatch(str(expected)):
            raise BackupError("Backup manifest contains an invalid checksum")
        path = archive.joinpath(*parts)
        if _has_link_ancestor(path) or not path.is_file() or not path.resolve().is_relative_to(archive):
            raise BackupError("Backup file is missing or unsafe: " + name)
        if name == PRIVATE_RETENTION_PATH and path.stat().st_size > MAX_RETENTION_CONFIGURATION_BYTES:
            raise BackupError("Private retention configuration is missing or invalid")
        if checksum(path) != expected:
            raise BackupError("Backup checksum mismatch: " + name)
    actual = set()
    # Inspect immediate children before walk descends into directories. Unlike
    # symlinks, Windows junctions need an explicit check even with followlinks off.
    for directory, children, names in os.walk(archive, topdown=True, followlinks=False,
                                            onerror=_inventory_error):
        for name in children + names:
            path = Path(directory) / name
            if _is_reparse_point(path):
                raise BackupError("Backup contains a symbolic link")
            if path.is_file():
                actual.add(path.relative_to(archive).as_posix())
            elif not path.is_dir():
                raise BackupError("Backup contains an unsupported filesystem node")
    if actual != set(files) | {"manifest.json"}:
        raise BackupError("Backup contains unlisted or missing files")
    if schema_version == 3:
        if manifest["operation_mode"] != "FIXTURE" or RECEIPT_PATH not in files:
            raise BackupError("Fixture receipt snapshot is required only for FIXTURE schema 3")
        _read_receipts(archive / RECEIPT_PATH)
        if any(path.is_dir() for path in (archive / "mock").rglob("*")):
            raise BackupError("Fixture receipt snapshot contains an unsupported path")
    if schema_version >= 2:
        if not CONFIGURATION_FILES.issubset(files):
            raise BackupError("Backup configuration snapshot is incomplete")
        configuration_dir = archive / "configuration"
        if any(path.is_dir() for path in configuration_dir.rglob("*")):
            raise BackupError("Backup configuration snapshot contains an unsupported path")
        compose_path = configuration_dir / "compose.yml"
        if compose_path.stat().st_size > MAX_COMPOSE_SNAPSHOT_BYTES:
            raise BackupError("Backup Compose snapshot exceeds its size limit")
        if checksum(compose_path) != manifest["compose_sha256"]:
            raise BackupError("Archived Compose source does not match its recorded hash")
        _read_runtime_configuration(configuration_dir / "runtime.json", manifest["operation_mode"])
        if PRIVATE_RETENTION_PATH in files:
            retention = archive / PRIVATE_RETENTION_PATH
            try:
                _validate_retention_configuration(retention.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                raise BackupError("Private retention configuration is missing or invalid") from None
    return manifest


def _run(command: list[str], *, environment: dict[str, str] | None = None,
         stdin=None, stdout=None, timeout: int = 120, action: str) -> bytes:
    capture_stdout = stdout is None
    captured = []
    captured_size = 0
    output_limit_exceeded = threading.Event()

    def drain(stream, *, retain_limit=None):
        nonlocal captured_size
        try:
            while True:
                chunk = stream.read(_OUTPUT_CHUNK_BYTES)
                if not chunk:
                    return
                if retain_limit is None:
                    continue
                available = max(0, retain_limit - captured_size)
                if available:
                    captured.append(chunk[:available])
                    captured_size += min(len(chunk), available)
                if len(chunk) > available:
                    output_limit_exceeded.set()
        except (OSError, ValueError):
            return

    def stop_child(process):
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
            process.wait()

    try:
        process = subprocess.Popen(command, cwd=ROOT, env=environment, stdin=stdin,
                                   stdout=subprocess.PIPE if capture_stdout else stdout,
                                   stderr=subprocess.PIPE, shell=False)
    except OSError as exc:
        raise BackupError(f"{action} could not complete; inspect Docker state") from exc
    readers = [threading.Thread(target=drain, args=(process.stderr,), daemon=True)]
    if capture_stdout:
        readers.append(threading.Thread(target=drain,
            kwargs={"stream": process.stdout, "retain_limit": MAX_CAPTURED_STDOUT_BYTES}, daemon=True))
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + timeout
    try:
        while process.poll() is None:
            if output_limit_exceeded.is_set():
                stop_child(process)
                raise BackupError(f"{action} exceeded the captured-output limit")
            if time.monotonic() >= deadline:
                stop_child(process)
                raise BackupError(f"{action} could not complete; inspect Docker state")
            time.sleep(0.01)
        returncode = process.wait()
        for reader in readers:
            reader.join(timeout=1)
        if output_limit_exceeded.is_set():
            raise BackupError(f"{action} exceeded the captured-output limit")
        if returncode:
            raise BackupError(f"{action} failed with exit code {returncode}; inspect Docker logs")
        return b"".join(captured) if capture_stdout else b""
    finally:
        if process.poll() is None:
            stop_child(process)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        for reader in readers:
            reader.join(timeout=1)


def _compose(project: str, *arguments: str, environment: dict[str, str] | None = None,
             stdin=None, stdout=None, timeout: int = 120, action: str) -> bytes:
    return _run(["docker", "compose", "-p", project, *arguments], environment=environment,
                stdin=stdin, stdout=stdout, timeout=timeout, action=action)


def _config(mode: str | None = None, port: int | None = None) -> dict[str, str]:
    if not (ROOT / ".env").is_file():
        raise BackupError("Project-local .env is missing; run python -m cli.init_env first")
    environment = os.environ.copy()
    if mode:
        environment["MJOBS_OPERATION_MODE"] = mode
        environment["MJOBS_COMPOSE_MOCK"] = "1" if mode == "FIXTURE" else "0"
        environment["COMPOSE_PROFILES"] = "fixture" if mode == "FIXTURE" else ""
    if port:
        environment["MJOBS_PORT"] = str(port)
    return environment


def _service_states(project: str, environment: dict[str, str]) -> dict[str, str]:
    raw = _compose(project, "ps", "-a", "--format", "json", environment=environment,
                   action="Inspect project services").decode("utf-8")
    states: dict[str, str] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=_unique_json_object)
        except (UnicodeError, ValueError):
            raise BackupError("Project services could not be inspected") from None
        if (not isinstance(row, dict) or not isinstance(row.get("Service"), str)
                or not isinstance(row.get("State"), str)):
            raise BackupError("Project services could not be inspected")
        service, state = row["Service"], row["State"]
        if service not in states or state == "running":
            states[service] = state
    return states


def _container(project: str, service: str, environment: dict[str, str]) -> str:
    identifier = _compose(project, "ps", "-a", "-q", service, environment=environment,
                          action=f"Locate {service} container").decode("utf-8").strip()
    if not identifier or "\n" in identifier:
        raise BackupError(f"Exactly one {service} container is required")
    label = _run(["docker", "inspect", "--format", '{{ index .Config.Labels "com.docker.compose.project" }}',
                  identifier], action="Check container ownership").decode("utf-8").strip()
    if label != project:
        raise BackupError("Container belongs to another project")
    return identifier


def _sql(project: str, query: str, environment: dict[str, str]) -> str:
    result = _compose(project, "exec", "-T", "postgres", "psql", "-U", "mjobs", "-d", "mjobs",
                      "-AtX", "-c", query, environment=environment,
                      action="Read database backup metadata").decode("utf-8").strip()
    if not result or "\n" in result:
        raise BackupError("Database backup metadata is missing or ambiguous")
    return result


def create_backup(project: str, archive: Path, *, include_retention_config: bool = False) -> dict:
    if not PROJECT.fullmatch(project):
        raise BackupError("Invalid source project name")
    if _has_link_ancestor(archive):
        raise BackupError("Backup destination contains an unsafe link")
    if archive.exists() or archive.is_symlink():
        raise BackupError("Backup destination already exists; choose a new path")
    parent = archive.absolute().parent.resolve()
    if not parent.is_dir():
        raise BackupError("Backup parent directory does not exist")
    if type(include_retention_config) is not bool:
        raise BackupError("Private retention configuration capture requires explicit opt-in")
    if include_retention_config:
        _require_private_configuration_archive(parent)
    environment = _config()
    states = _service_states(project, environment)
    require_stopped_writers(states)
    container = _container(project, "api", environment)
    mode = _sql(project, "SELECT operation_mode FROM workspace_identity WHERE id='workspace'", environment)
    if mode not in ("PERSONAL", "FIXTURE"):
        raise BackupError("Database operation mode is not bound")
    revision = _sql(project, "SELECT version_num FROM alembic_version", environment)
    _require_quiescent(states, mode)
    retention = _retention_configuration_snapshot(container) if include_retention_config else None
    retention_payload = None
    if retention is not None:
        retention_payload = (json.dumps(retention, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(retention_payload) > MAX_RETENTION_CONFIGURATION_BYTES:
            raise BackupError("Private retention configuration is missing or invalid")
    stage = Path(tempfile.mkdtemp(prefix=".mjobs-backup-", dir=parent))
    try:
        _restrict_private_artifact_directory(stage)
        with _open_private_binary(stage / "database.dump") as stream:
            _compose(project, "exec", "-T", "postgres", "pg_dump", "-U", "mjobs", "-d", "mjobs",
                     "-Fc", "--no-owner", "--no-acl", environment=environment,
                     stdout=stream, timeout=600, action="Dump PostgreSQL")
        _require_quiescent(_service_states(project, environment), mode)
        documents = stage / "documents"
        _create_private_artifact_directory(documents)
        _run(["docker", "cp", container + ":/data/documents/.", str(documents)],
             action="Copy project documents", timeout=600)
        _require_quiescent(_service_states(project, environment), mode)
        # Playwright browser profiles may contain live cookies. They are not
        # documents and must not be carried into a portable backup.
        for directory, children, _ in os.walk(documents, topdown=True, followlinks=False,
                                              onerror=_inventory_error):
            for child in list(children):
                if _is_reparse_point(Path(directory) / child):
                    raise BackupError("Document volume contains an unsupported file type")
                if child != "browser-profile":
                    continue
                target = Path(directory) / child
                if not target.resolve().is_relative_to(documents.resolve()):
                    raise BackupError("Unsafe browser-profile path in document volume")
                shutil.rmtree(target)
                children.remove(child)
        files: dict[str, str] = {"database.dump": checksum(stage / "database.dump")}
        for path in sorted(documents.rglob("*")):
            if _is_reparse_point(path) or (not path.is_file() and not path.is_dir()):
                raise BackupError("Document volume contains an unsupported file type")
            if path.is_file():
                files[path.relative_to(stage).as_posix()] = checksum(path)
        compose_source = ROOT / "compose.yml"
        if not compose_source.is_file() or compose_source.is_symlink():
            raise BackupError("Public Compose source is missing or unsafe")
        if compose_source.stat().st_size > MAX_COMPOSE_SNAPSHOT_BYTES:
            raise BackupError("Public Compose source exceeds the snapshot size limit")
        configuration = stage / "configuration"
        _create_private_artifact_directory(configuration)
        shutil.copyfile(compose_source, configuration / "compose.yml")
        runtime_configuration = _runtime_configuration_snapshot(container, mode)
        (configuration / "runtime.json").write_text(
            json.dumps(runtime_configuration, indent=2) + "\n", encoding="utf-8")
        for name in sorted(CONFIGURATION_FILES):
            files[name] = checksum(stage.joinpath(*name.split("/")))
        if retention_payload is not None:
            retention_path = stage / PRIVATE_RETENTION_PATH
            retention_path.write_bytes(retention_payload)
            files[PRIVATE_RETENTION_PATH] = checksum(retention_path)
        if mode == "FIXTURE":
            required = _required_receipt_ids(project, environment)
            receipt_directory = stage / "mock"
            _create_private_artifact_directory(receipt_directory)
            mock = _container(project, "mock", environment)
            _run(["docker", "cp", mock + ":/data/.", str(receipt_directory)],
                 action="Copy fixture provider receipts", timeout=120)
            # Docker seeds /data from the image, including its empty document
            # directory. It is not provider state and must not enter the archive.
            image_documents = receipt_directory / "documents"
            if image_documents.is_dir() and not image_documents.is_symlink() and not any(image_documents.iterdir()):
                image_documents.rmdir()
            if any(path.name != "receipts.json" or not path.is_file() or path.is_symlink()
                   for path in receipt_directory.iterdir()):
                raise BackupError("Fixture receipt volume contains an unsupported file")
            receipt_path = stage / RECEIPT_PATH
            if not receipt_path.exists() and not required:
                receipt_path.write_text("{}\n", encoding="utf-8")
            receipts = _read_receipts(receipt_path)
            if not required.issubset(receipts):
                raise BackupError("Fixture receipt snapshot is missing application history; preserve source for recovery")
            files[RECEIPT_PATH] = checksum(receipt_path)
        manifest = {
            "schema_version": 3 if mode == "FIXTURE" else 2,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_project": project,
            "operation_mode": mode,
            "alembic_revision": revision,
            "compose_sha256": checksum(compose_source),
            "files": files,
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        _restrict_private_artifact_tree(stage)
        verify_backup(stage)
        _require_quiescent(_service_states(project, environment), mode)
        if archive.exists() or archive.is_symlink():
            raise BackupError("Backup destination appeared during capture; refusing overwrite")
        os.rename(stage, archive)
        return manifest
    finally:
        if stage.exists():
            if stage.resolve().parent != parent or not stage.name.startswith(".mjobs-backup-"):
                raise BackupError("Refusing to remove an unexpected staging directory")
            shutil.rmtree(stage)


def _volumes() -> list[str]:
    return _run(["docker", "volume", "ls", "--format", "{{.Name}}"],
                action="Inspect Docker volumes").decode("utf-8").splitlines()


def _wait_ready(port: int) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/readiness", timeout=5) as response:
                status = json.load(response, object_pairs_hook=_unique_json_object)
            if status.get("status") == "ready":
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/settings", timeout=5) as response:
                    settings = json.load(response, object_pairs_hook=_unique_json_object)
                if settings.get("external_submission_enabled") is False:
                    return
                raise BackupError("Restored application did not keep external submission disabled")
        except (OSError, urllib.error.URLError, ValueError):
            pass
        time.sleep(1)
    raise BackupError("Restored project did not become ready within 120 seconds")


def verify_credential_recoverability(database_url: str) -> int:
    """Require the configured key to decrypt every saved credential without returning values."""
    if not isinstance(database_url, str) or not database_url:
        raise BackupError("Restored database configuration is unavailable")
    try:
        return _verify_saved_credentials(database_url)
    except CredentialConfigurationError:
        raise BackupError(
            "Saved provider credentials could not be verified; use the original credential-encryption key"
        ) from None
    except Exception:  # noqa: BLE001 - credential verification is a privacy boundary
        # Driver setup, query and disposal errors may contain database URLs or SQL parameters.
        raise BackupError("Restored credential store unavailable") from None


def _verify_saved_credentials(database_url: str) -> int:
    store = Store(database_url)
    try:
        cipher = CredentialCipher.from_environment()
        with store.engine.connect() as connection:
            rows = connection.execute(
                models.provider_credentials.select().with_only_columns(
                    models.provider_credentials.c.profile_id,
                    models.provider_credentials.c.provider,
                    models.provider_credentials.c.encrypted_secret,
                )
            )
            count = 0
            for profile_id, provider, encrypted in rows:
                cipher.decrypt(profile_id, provider, encrypted)
                count += 1
        return count
    finally:
        store.engine.dispose()


def restore_backup(archive: Path, project: str, port: int,
                   image: str = "mjobs-local:spine", *, start_application: bool = True) -> dict:
    """Pin verified bytes before Docker calls can race source-archive edits."""
    manifest = verify_backup(archive)
    archive = archive.resolve()
    # Restore is a multi-step operation. Rechecking the caller's archive
    # before each Docker call would still let a changed file reach pg_restore
    # or docker cp. Copy only the verified inventory into an owned snapshot,
    # verify the copied bytes, and use that tree for the entire operation.
    with tempfile.TemporaryDirectory(prefix="mjobs-restore-snapshot-") as directory:
        snapshot = Path(directory)
        try:
            _restrict_private_artifact_directory(snapshot)
            _create_private_artifact_directory(snapshot / "documents")
            for name, expected in manifest["files"].items():
                source = archive.joinpath(*name.split("/"))
                if (not source.is_file() or source.is_symlink()
                        or not source.resolve().is_relative_to(archive)):
                    raise BackupError("Backup file changed before snapshot")
                current = source
                while current != archive:
                    if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
                        raise BackupError("Backup path changed before snapshot")
                    current = current.parent
                destination = snapshot.joinpath(*name.split("/"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                # Pre-create the destination owner-only before copying any bytes.
                with _open_private_binary(destination):
                    pass
                shutil.copyfile(source, destination, follow_symlinks=False)
                if destination.is_symlink() or checksum(destination) != expected:
                    raise BackupError("Backup checksum mismatch while preparing restore snapshot")
            # Pin validated metadata as well; never reread a replaced manifest.
            (snapshot / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            _restrict_private_artifact_tree(snapshot)
            if verify_backup(snapshot) != manifest:
                raise BackupError("Backup metadata changed while preparing restore snapshot")
        except OSError:
            raise BackupError("Restore snapshot could not be prepared") from None
        return _restore_verified_snapshot(snapshot, manifest, project, port, image,
                                          start_application=start_application)


def _restore_verified_snapshot(archive: Path, manifest: dict, project: str, port: int,
                               image: str = "mjobs-local:spine", *, start_application: bool = True) -> dict:
    if checksum(ROOT / "compose.yml") != manifest["compose_sha256"]:
        raise BackupError("Compose configuration differs from the backup; use matching code")
    if not 1024 <= port <= 65535:
        raise BackupError("Restore port must be between 1024 and 65535")
    environment = _config(manifest["operation_mode"], port)
    containers = _compose(project, "ps", "-a", "-q", environment=environment,
                          action="Inspect restore target").decode("utf-8").splitlines()
    require_empty_target(project, manifest["source_project"], containers, _volumes())
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/:@-]{0,254}", image):
        raise BackupError("Restore image reference is invalid")
    _run(["docker", "image", "inspect", image], action="Check local application image")
    _compose(project, "up", "-d", "--wait", "--wait-timeout", "120", "postgres", environment=environment,
             timeout=180, action="Start fresh PostgreSQL")
    if _sql(project, "SELECT count(*) FROM pg_tables WHERE schemaname='public'", environment) != "0":
        raise BackupError("Fresh target database unexpectedly contains tables; refusing restore")
    with (archive / "database.dump").open("rb") as stream:
        _compose(project, "exec", "-T", "postgres", "pg_restore", "-U", "mjobs", "-d", "mjobs",
                 "--clean", "--if-exists", "--no-owner", "--no-acl", "--exit-on-error",
                 "--single-transaction", environment=environment, stdin=stream,
                 timeout=600, action="Restore PostgreSQL")
    if _sql(project, "SELECT version_num FROM alembic_version", environment) != manifest["alembic_revision"]:
        raise BackupError("Restored migration revision differs from the backup")
    if _sql(project, "SELECT operation_mode FROM workspace_identity WHERE id='workspace'", environment) != manifest["operation_mode"]:
        raise BackupError("Restored workspace mode differs from the backup")
    if manifest["operation_mode"] == "FIXTURE":
        required = _required_receipt_ids(project, environment)
        receipts = _read_receipts(archive / RECEIPT_PATH) if manifest["schema_version"] == 3 else {}
        if not required.issubset(receipts):
            raise BackupError("Backup lacks fixture receipt history; application remains stopped for recovery")
    _compose(project, "run", "--rm", "--no-deps", "-T", "migrate", "python", "-m",
             "cli.provision_database", "--provision-only", environment=environment,
             timeout=120, action="Provision restored runtime database login")
    _compose(project, "run", "--rm", "--no-deps", "-T", "api", "python", "-m",
             "cli.local_backup", "verify-credentials", environment=environment,
             timeout=120, action="Verify restored credential encryption key")
    _compose(project, "create", "api", environment=environment,
             action="Create fresh document volume")
    container = _container(project, "api", environment)
    _run(["docker", "cp", str(archive / "documents") + os.sep + ".", container + ":/data/documents/"],
         timeout=600, action="Restore project documents")
    _compose(project, "run", "--rm", "--no-deps", "--user", "root", "api", "chown", "-R",
             "10001:10001", "/data/documents", environment=environment,
             timeout=600, action="Restore document ownership")
    with (archive / "manifest.json").open("rb") as stream:
        _compose(project, "run", "--rm", "--no-deps", "-T", "--user", "10001:10001",
                 "api", "python", "-m", "cli.local_backup", "prepare-upload-permissions",
                 environment=environment, stdin=stream, timeout=600,
                 action="Prepare restored upload permissions")
    with (archive / "manifest.json").open("rb") as stream:
        _compose(project, "run", "--rm", "--no-deps", "-T", "api", "python", "-m",
                 "cli.local_backup", "verify-documents", environment=environment,
                 stdin=stream, timeout=600, action="Verify restored documents")
    if manifest["operation_mode"] == "FIXTURE" and manifest["schema_version"] == 3:
        _compose(project, "create", "mock", environment=environment,
                 action="Create fresh fixture receipt volume")
        mock = _container(project, "mock", environment)
        _run(["docker", "cp", str(archive / RECEIPT_PATH), mock + ":/data/receipts.json"],
             timeout=120, action="Restore fixture provider receipts")
        _compose(project, "run", "--rm", "--no-deps", "--user", "root", "mock", "chown",
                 "10001:10001", "/data/receipts.json", environment=environment,
                 action="Restore fixture receipt ownership")
        _compose(project, "run", "--rm", "--no-deps", "--user", "10001:10001", "mock", "chmod",
                 "600", "/data/receipts.json", environment=environment,
                 action="Protect fixture receipt permissions")
    if start_application:
        _compose(project, "up", "-d", "--no-build", "--wait", "--wait-timeout", "180",
                 environment=environment, timeout=240, action="Start restored application")
        _wait_ready(port)
    return manifest


def verify_document_tree(manifest: dict, root: Path) -> None:
    """Confirm that the restored volume has exactly the archived document files."""
    documents = root / "documents"
    if _has_link_ancestor(documents) or not documents.is_dir():
        raise BackupError("Restored document directory is missing or unsafe")
    expected_files = {name for name in manifest["files"] if name.startswith("documents/")}
    actual_files: set[str] = set()
    for directory, children, names in os.walk(documents, topdown=True, followlinks=False,
                                            onerror=_inventory_error):
        for name in children + names:
            path = Path(directory) / name
            if _is_reparse_point(path) or (not path.is_file() and not path.is_dir()):
                raise BackupError("Restored document volume contains an unsafe file")
            if path.is_file():
                actual_files.add(path.relative_to(root).as_posix())
    if actual_files != expected_files:
        raise BackupError("Restored document volume contains unlisted or missing files")
    for name, expected in manifest["files"].items():
        if not name.startswith("documents/"):
            continue
        parts = name.split("/")
        if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
            raise BackupError("Unsafe document path")
        path = root.joinpath(*parts)
        if not path.is_file() or path.is_symlink() or checksum(path) != expected:
            raise BackupError("Restored document checksum mismatch")


def prepare_restored_upload_permissions(manifest: dict, root: Path) -> None:
    """Normalize only a fresh, stopped restore target's uploaded originals.

    The byte-only manifest does not retain original modes. The existing
    inventory/hash check runs before mutation; descriptor checks then constrain
    chmod to the uploads subtree. This is not an atomic hostile-writer defense.
    """
    error = "Restored upload permissions could not be prepared"
    try:
        if (os.name != "posix"
                or os.open not in getattr(os, "supports_dir_fd", ())
                or os.listdir not in getattr(os, "supports_fd", ())
                or not callable(getattr(os, "fchmod", None))
                or not callable(getattr(os, "fstat", None))
                or any(not getattr(os, flag, 0)
                       for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY"))):
            raise BackupError(error)
        verify_document_tree(manifest, root)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)

        def visit(directory_fd: int, *, normalize: bool) -> None:
            if not stat.S_ISDIR(os.fstat(directory_fd).st_mode):
                raise BackupError(error)
            for name in sorted(os.listdir(directory_fd)):
                if name in ("", ".", "..") or any(character in name for character in ("/", "\\", ":")):
                    raise BackupError(error)
                child = os.open(name, flags, dir_fd=directory_fd)
                try:
                    metadata = os.fstat(child)
                    if stat.S_ISDIR(metadata.st_mode):
                        visit(child, normalize=normalize)
                    elif stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                        # Fresh copyfile/docker-cp targets have no shared file
                        # links. Never change a potentially aliased original.
                        if normalize:
                            os.fchmod(child, 0o600)
                            checked = os.fstat(child)
                            if (not stat.S_ISREG(checked.st_mode) or checked.st_nlink != 1
                                    or stat.S_IMODE(checked.st_mode) != 0o600):
                                raise BackupError(error)
                    else:
                        raise BackupError(error)
                finally:
                    os.close(child)
            if normalize:
                os.fchmod(directory_fd, 0o700)
                checked = os.fstat(directory_fd)
                if not stat.S_ISDIR(checked.st_mode) or stat.S_IMODE(checked.st_mode) != 0o700:
                    raise BackupError(error)

        documents_fd = os.open(root / "documents", flags | os.O_DIRECTORY)
        try:
            if not stat.S_ISDIR(os.fstat(documents_fd).st_mode):
                raise BackupError(error)
            try:
                uploads_fd = os.open("uploads", flags | os.O_DIRECTORY, dir_fd=documents_fd)
            except FileNotFoundError:
                if any(name.startswith("documents/uploads/") for name in manifest["files"]):
                    raise BackupError(error) from None
                return
            try:
                # Validate every node before changing any mode. Repeat type and
                # link checks on descriptors during the mutating traversal.
                visit(uploads_fd, normalize=False)
                visit(uploads_fd, normalize=True)
            finally:
                os.close(uploads_fd)
        finally:
            os.close(documents_fd)
    except (OSError, ValueError, TypeError, KeyError, AttributeError,
            NotImplementedError, RecursionError):
        raise BackupError(error) from None


def _read_manifest_from_stdin(error: str) -> dict:
    """Parse the restore manifest without accepting ambiguous JSON metadata."""
    try:
        manifest = json.load(sys.stdin, object_pairs_hook=_unique_json_object)
    except (UnicodeError, ValueError, TypeError):
        raise BackupError(error) from None
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict)
            or any(not isinstance(name, str) or not isinstance(value, str)
                   for name, value in manifest["files"].items())):
        raise BackupError(error) from None
    return manifest


def prepare_upload_permissions_from_stdin() -> None:
    """Explicit mutating step in the fresh application volume, as its API UID."""
    manifest = _read_manifest_from_stdin("Restored upload permissions could not be prepared")
    prepare_restored_upload_permissions(manifest, Path("/data"))
    print("Restored upload permissions prepared")


def verify_documents_from_stdin() -> None:
    """Run in the application image against its mounted document volume."""
    manifest = _read_manifest_from_stdin("Restored documents could not be verified")
    verify_document_tree(manifest, Path("/data"))
    print("Restored documents verified")


def main() -> int:
    parser = PrivateArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("--archive", type=Path, required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("--project", required=True)
    backup.add_argument("--archive", type=Path, required=True)
    backup.add_argument("--include-retention-config", action="store_true",
                        help="Retain validated private retention paths in a private archive for manual review only")
    restore = commands.add_parser("restore")
    restore.add_argument("--archive", type=Path, required=True)
    restore.add_argument("--target-project", required=True)
    restore.add_argument("--port", type=int, required=True)
    restore.add_argument("--image", default="mjobs-local:spine",
                         help="Already-present image selected for the isolated restore")
    restore.add_argument("--leave-stopped", action="store_true",
                         help="Leave application services stopped after restoring the data")
    commands.add_parser("verify-credentials", help=argparse.SUPPRESS)
    commands.add_parser("verify-documents", help=argparse.SUPPRESS)
    commands.add_parser("prepare-upload-permissions", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.command == "verify":
            manifest = verify_backup(args.archive)
            print(f"Backup verified: {len(manifest['files'])} files; mode {manifest['operation_mode']}")
            if manifest["schema_version"] == 2:
                print("Configuration snapshot: configuration/runtime.json (manual review only; settings are not applied)")
        elif args.command == "backup":
            manifest = (create_backup(args.project, args.archive, include_retention_config=True)
                        if args.include_retention_config else create_backup(args.project, args.archive))
            print(f"Backup created: {len(manifest['files'])} files; mode {manifest['operation_mode']}")
            print("Configuration snapshot: non-secret runtime settings saved for manual review")
            if PRIVATE_RETENTION_PATH in manifest["files"]:
                print("Private retention configuration retained for manual review only; never applied")
        elif args.command == "restore":
            manifest = restore_backup(args.archive, args.target_project, args.port, args.image,
                                      start_application=not args.leave_stopped)
            print(f"Restored {manifest['operation_mode']} project {args.target_project} at 127.0.0.1:{args.port}")
            if manifest["schema_version"] == 2:
                print("Configuration snapshot: configuration/runtime.json (manual review only; settings are not applied)")
        elif args.command == "verify-credentials":
            count = verify_credential_recoverability(os.environ.get("MJOBS_DATABASE_URL"))
            print(f"Saved provider credentials verified: {count}")
        elif args.command == "verify-documents":
            verify_documents_from_stdin()
        elif args.command == "prepare-upload-permissions":
            prepare_upload_permissions_from_stdin()
    except BackupError as exc:
        if args.command == "restore":
            parser.exit(2, f"Restore failed: {exc}. A new target may be partial; preserve it for diagnosis.\n")
        if args.command == "verify-credentials":
            parser.exit(2, f"Credential verification failed: {exc}\n")
        parser.exit(2, f"Backup refused: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
