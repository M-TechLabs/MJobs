"""Encrypted cookie-only state for isolated browser acceptance fixtures.

This is not a production session store. Callers provide a fresh 32-byte key
and a private fixture directory; no environment or credential lookup occurs.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from urllib.parse import urlsplit

from services.credentials.vault import CredentialCipher, CredentialConfigurationError
from services.documents.private_storage import (
    require_private_directory,
    require_private_file_descriptor,
    require_private_file_path,
)


VERSION = 1
FIXTURE_TTL_SECONDS = 120
FIXTURE_WORKSPACE_ID = "synthetic-workspace"
FIXTURE_PROFILE_IDS = frozenset({"synthetic-profile", "synthetic-profile-b"})
FIXTURE_SESSION_IDS = frozenset({"session-a", "session-b"})
MAX_COOKIE_VALUE = 1024
MAX_CIPHERTEXT_BYTES = 4096
MAX_ENTRY_BYTES = ((MAX_CIPHERTEXT_BYTES + 2) // 3) * 4 + 128
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_COOKIE_NAME = "mjobs_fixture_session"


class EncryptedFixtureSessionError(ValueError):
    """Safe, value-free fixture state rejection."""


def _reject() -> EncryptedFixtureSessionError:
    return EncryptedFixtureSessionError("FIXTURE_SESSION_UNAVAILABLE")


def _identity(value: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise _reject()
    return value


def _clock(value: int | float | None) -> float:
    clock = time.time() if value is None else value
    if type(clock) not in (int, float):
        raise _reject()
    try:
        clock = float(clock)
    except (OverflowError, ValueError):
        raise _reject() from None
    if not math.isfinite(clock) or not 0 <= clock <= 253402300799:
        raise _reject()
    return clock


def _scope(workspace_id: str, profile_id: str, session_id: str,
           origin: str) -> tuple[str, str, str, str, bytes]:
    if workspace_id != FIXTURE_WORKSPACE_ID:
        raise _reject()
    profile_id, session_id = _identity(profile_id), _identity(session_id)
    if profile_id not in FIXTURE_PROFILE_IDS or session_id not in FIXTURE_SESSION_IDS:
        raise _reject()
    try:
        parts = urlsplit(origin)
        if (parts.scheme != "http" or parts.hostname != "127.0.0.1"
                or parts.username or parts.password or parts.path not in ("", "/")
                or parts.query or parts.fragment or not 1 <= parts.port <= 65535):
            raise _reject()
        origin = f"http://127.0.0.1:{parts.port}"
    except (ValueError, TypeError):
        raise _reject() from None
    scope = [workspace_id, profile_id, session_id, origin]
    encoded = json.dumps(scope, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return workspace_id, profile_id, session_id, origin, encoded


def _entry_path(root: Path, scope_bytes: bytes) -> Path:
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise _reject()
    require_private_directory(root)
    # Full scope prevents same-named sessions on different profiles/origins colliding.
    name = f"session-{hashlib.sha256(scope_bytes).hexdigest()}.json"
    target = root / name
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise _reject()
    if target.exists():
        require_private_file_path(target, expected_root=root)
    return target


def _cipher(key: bytes) -> CredentialCipher:
    if not isinstance(key, bytes) or len(key) != 32:
        raise _reject()
    return CredentialCipher(key)


def _provider(scope_bytes: bytes) -> str:
    return "mjobs-fixture-browser-session-v1:" + scope_bytes.decode("ascii")


@contextmanager
def _opened_entry(target: Path, root: Path):
    """Hold one capped regular entry open after path and descriptor admission."""
    require_private_file_path(target, expected_root=root)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(target, flags)
    try:
        require_private_file_descriptor(descriptor)
        info = os.fstat(descriptor)
        path_info = os.stat(target, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or not stat.S_ISREG(path_info.st_mode)
                or (info.st_dev, info.st_ino) != (path_info.st_dev, path_info.st_ino)
                or info.st_size > MAX_ENTRY_BYTES):
            raise _reject()
        require_private_file_path(target, expected_root=root)
        yield descriptor
    finally:
        os.close(descriptor)


def _read_descriptor(descriptor: int) -> bytes:
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks = bytearray()
    while len(chunks) <= MAX_ENTRY_BYTES:
        chunk = os.read(descriptor, min(65536, MAX_ENTRY_BYTES + 1 - len(chunks)))
        if not chunk:
            break
        chunks.extend(chunk)
    if len(chunks) > MAX_ENTRY_BYTES:
        raise _reject()
    return bytes(chunks)


def _decode_state(*, root: Path, key: bytes, scope: tuple[str, str, str, str, bytes],
                  now: int | float | None, allow_expired: bool,
                  descriptor: int | None = None) -> tuple[dict, Path]:
    workspace_id, profile_id, session_id, origin, scope_bytes = scope
    target = _entry_path(root, scope_bytes)
    try:
        if descriptor is None:
            with _opened_entry(target, root) as opened:
                raw = _read_descriptor(opened)
        else:
            raw = _read_descriptor(descriptor)
        envelope = json.loads(raw.decode("ascii"))
        if (not isinstance(envelope, dict) or set(envelope) != {"version", "ciphertext"}
                or type(envelope["version"]) is not int or envelope["version"] != VERSION
                or not isinstance(envelope["ciphertext"], str)):
            raise _reject()
        encrypted = base64.b64decode(envelope["ciphertext"], validate=True)
        if len(encrypted) > MAX_CIPHERTEXT_BYTES:
            raise _reject()
        plaintext = _cipher(key).decrypt(profile_id, _provider(scope_bytes), encrypted)
        record = json.loads(plaintext)
        if (not isinstance(record, dict) or set(record) != {
                "version", "workspace", "profile", "session", "origin", "expires_at", "cookie"}
                or type(record["version"]) is not int or record["version"] != VERSION
                or record["workspace"] != workspace_id or record["profile"] != profile_id
                or record["session"] != session_id or record["origin"] != origin
                or type(record["expires_at"]) is not int):
            raise _reject()
        if not allow_expired and record["expires_at"] <= _clock(now):
            raise _reject()
        cookie = record["cookie"]
        if (not isinstance(cookie, dict) or set(cookie) != {
                "name", "value", "domain", "path", "httpOnly", "secure", "sameSite", "expires"}
                or cookie["name"] != _COOKIE_NAME or cookie["value"] == ""
                or not isinstance(cookie["value"], str) or len(cookie["value"]) > MAX_COOKIE_VALUE
                or not re.fullmatch(r"[A-Za-z0-9._~-]+", cookie["value"])
                or cookie["domain"] != "127.0.0.1" or cookie["path"] != "/"
                or cookie["httpOnly"] is not True or cookie["secure"] is not False
                or cookie["sameSite"] != "Lax" or type(cookie["expires"]) not in (int, float)
                or cookie["expires"] != -1):
            raise _reject()
        return {"cookies": [cookie], "origins": []}, target
    except (CredentialConfigurationError, OSError, UnicodeError, TypeError, KeyError,
            ValueError, json.JSONDecodeError):
        raise _reject() from None


def encrypt_cookie_state(*, root: Path, key: bytes, workspace_id: str,
                         profile_id: str, session_id: str, origin: str,
                         cookie_value: str, now: int | float | None = None) -> Path:
    """Validate and atomically persist one fixed-scope host-only cookie."""
    scope = _scope(workspace_id, profile_id, session_id, origin)
    workspace_id, profile_id, session_id, origin, scope_bytes = scope
    clock = _clock(now)
    if (not isinstance(cookie_value, str) or not cookie_value
            or len(cookie_value) > MAX_COOKIE_VALUE
            or not re.fullmatch(r"[A-Za-z0-9._~-]+", cookie_value)):
        raise _reject()
    root = Path(root)
    target = _entry_path(root, scope_bytes)
    record = {"version": VERSION, "workspace": workspace_id, "profile": profile_id,
              "session": session_id, "origin": origin, "expires_at": int(clock + FIXTURE_TTL_SECONDS),
              "cookie": {"name": _COOKIE_NAME, "value": cookie_value,
                         "domain": "127.0.0.1", "path": "/", "httpOnly": True,
                         "secure": False, "sameSite": "Lax", "expires": -1}}
    try:
        encrypted = _cipher(key).encrypt(
            profile_id, _provider(scope_bytes), json.dumps(record, sort_keys=True, separators=(",", ":")))
        if len(encrypted) > MAX_CIPHERTEXT_BYTES:
            raise _reject()
        envelope = json.dumps({"version": VERSION,
                               "ciphertext": base64.b64encode(encrypted).decode("ascii")},
                              separators=(",", ":")).encode("ascii")
        require_private_directory(root)
        # Revalidate a pre-existing destination immediately before replacement.
        target = _entry_path(root, scope_bytes)
        with ExitStack() as stack:
            descriptor, temporary = tempfile.mkstemp(prefix=".session-", suffix=".tmp", dir=root)
            stack.callback(lambda: Path(temporary).unlink(missing_ok=True))
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            stream = stack.enter_context(os.fdopen(descriptor, "wb"))
            require_private_file_descriptor(stream.fileno())
            stream.write(envelope)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            require_private_directory(root)
            target = _entry_path(root, scope_bytes)
            os.replace(temporary, target)
            require_private_file_path(target, expected_root=root)
        return target
    except (CredentialConfigurationError, OSError, UnicodeError, TypeError, ValueError):
        raise _reject() from None


def decrypt_cookie_state(*, root: Path, key: bytes, workspace_id: str,
                         profile_id: str, session_id: str, origin: str,
                         now: int | float | None = None) -> dict:
    """Return exact-scope unexpired Playwright cookie-only state."""
    scope = _scope(workspace_id, profile_id, session_id, origin)
    state, _ = _decode_state(root=root, key=key, scope=scope, now=now, allow_expired=False)
    return state


def revoke_cookie_state(*, root: Path, key: bytes, workspace_id: str,
                        profile_id: str, session_id: str, origin: str) -> None:
    """Delete only the authenticated, private entry for the complete fixture scope."""
    scope = _scope(workspace_id, profile_id, session_id, origin)
    target = _entry_path(root, scope[4])
    try:
        with _opened_entry(target, Path(root)) as descriptor:
            _decode_state(root=root, key=key, scope=scope, now=None, allow_expired=True,
                          descriptor=descriptor)
            opened = os.fstat(descriptor)
        require_private_file_path(target, expected_root=root)
        current = os.stat(target, follow_symlinks=False)
        if (not stat.S_ISREG(current.st_mode)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise _reject()
        target.unlink()
    except (OSError, TypeError, ValueError):
        raise _reject() from None
