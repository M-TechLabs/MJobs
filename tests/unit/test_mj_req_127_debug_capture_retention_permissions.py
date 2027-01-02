"""MJ-REQ-127: retention must not create or prune through a broad capture root."""
from __future__ import annotations

import os
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from services.applications import debug_capture
from services.applications.debug_capture import prune_debug_captures
from services.documents import private_storage

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)


def _broaden(path: Path, *, directory: bool) -> None:
    if os.name == "nt":
        subprocess.run(
            ["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
            capture_output=True, text=True, check=True, timeout=30,
        )
    else:
        os.chmod(path, 0o755 if directory else 0o644)


def _require_private_directory(path: Path) -> None:
    if os.name == "nt":
        private_storage.require_private_directory(path)
        return
    info = path.lstat()
    assert stat.S_ISDIR(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o700
    assert info.st_uid == os.geteuid()


def _require_private_artifact(path: Path) -> None:
    if os.name == "nt":
        import msvcrt

        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            handle = msvcrt.get_osfhandle(descriptor)
            advapi, kernel, wintypes = private_storage._win32()
            owner, trustees = private_storage._dacl_sid_sets(handle)
            current = private_storage._token_user_sid(advapi, kernel, wintypes)
            assert private_storage.file_handle_acl_verdict(handle) == "private"
            assert owner == current
            assert trustees == [(0, 0, current)]
        finally:
            os.close(descriptor)
        return
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_uid == os.geteuid()


def test_prune_debug_captures_creates_private_capture_root(tmp_path):
    root = tmp_path / "debug-captures"
    assert not root.exists()

    assert prune_debug_captures(root, now=NOW) == []

    _require_private_directory(root)


def test_prune_debug_captures_migrates_existing_broad_root_without_data_loss(tmp_path):
    root = tmp_path / "debug-captures"
    keep = root / ("b" * 32)
    keep.mkdir(parents=True)
    marker = keep / "metadata.json"
    marker.write_bytes(b'{"kept": true}\n')
    _broaden(root, directory=True)
    _broaden(keep, directory=True)
    _broaden(marker, directory=False)

    assert prune_debug_captures(root, now=NOW) == []

    _require_private_directory(root)
    _require_private_directory(keep)
    _require_private_artifact(marker)
    assert marker.read_bytes() == b'{"kept": true}\n'


def test_prune_debug_captures_fails_closed_before_deleting_in_broad_root(
        tmp_path, monkeypatch):
    root = tmp_path / "debug-captures"
    expired = root / ("a" * 32)
    expired.mkdir(parents=True)
    marker = expired / "metadata.json"
    marker.write_bytes(b"SYNTHETIC_PRESERVE")
    _broaden(root, directory=True)
    _broaden(expired, directory=True)
    _broaden(marker, directory=False)
    epoch = (NOW.replace(day=1)).timestamp()
    os.utime(expired, (epoch, epoch))

    def fail(_path):
        raise OSError("synthetic permission restriction failure")

    monkeypatch.setattr(debug_capture, "_restrict_capture_directory", fail)

    with pytest.raises(OSError):
        prune_debug_captures(root, now=NOW)

    assert expired.is_dir()
    assert marker.read_bytes() == b"SYNTHETIC_PRESERVE"
