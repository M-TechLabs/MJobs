"""Check actual permissions on synthetic replacement and recovered credentials."""
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from cli import migration_precondition
from cli import protected_config_backup as backup
from services.documents import private_storage
from services.notifications.contract import NotificationError
from tests.unit.test_mj_req_127_windows_private_files import (
    _assert_owner_only,
    _broaden_acl,
)
from tests.unit.test_notification_credential_file_safety import selected


def assert_private(path):
    if os.name == "nt":
        if path.is_dir():
            migration_precondition.require_private_parent(path)
        else:
            migration_precondition.require_private_file(path)
    else:
        assert path.stat().st_uid == os.geteuid()
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)


@pytest.mark.parametrize("kind", ["token", "smtp"])
def test_reader_rechecks_replaced_credential_before_use(tmp_path, kind, caplog, capsys):
    path = tmp_path / "credential"
    read = selected(tmp_path, kind, path)
    for value in ("synthetic_prior", "synthetic_rotated"):
        replacement = tmp_path / "replacement"
        replacement.write_text(value, encoding="ascii")
        if os.name == "nt":
            _broaden_acl(replacement)
            with replacement.open("rb") as stream, pytest.raises(private_storage.PrivateStorageError):
                private_storage.require_private_file_descriptor(stream.fileno())
        else:
            replacement.chmod(0o644)
        replacement.replace(path)
        if os.name != "nt":
            with pytest.raises(NotificationError, match="NOTIFICATION_CREDENTIAL_UNAVAILABLE"):
                read()
            assert stat.S_IMODE(path.stat().st_mode) == 0o644
            path.chmod(0o600)
        assert read() == value
        if os.name == "nt":
            _assert_owner_only(path)
        else:
            assert_private(path)
        assert selected(tmp_path, kind, path)() == value
        output = capsys.readouterr()
        assert value not in caplog.text + output.out + output.err


def test_rekey_backup_and_restore_private_files(tmp_path, monkeypatch, capsys, caplog):
    root = tmp_path / "private"
    private_storage.create_private_directory(root)
    source, keys, archives, recovery = (root / name for name in
                                        ("source", "keys", "archives", "recovery"))
    for directory in (source, keys, archives, recovery):
        private_storage.create_private_directory(directory)
    if os.name == "nt":
        # Only omit host ancestors above the private fixture. Keep the actual
        # NTFS query and production OWNER RIGHTS, owner and DACL validation for
        # every component within it, including each empty staging file.
        run = subprocess.run

        def query_fixture(command, **kwargs):
            if command[0] != "powershell.exe":
                return run(command, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)
            path = Path(kwargs["env"]["MJOBS_PRIVATE_PARENT"])
            depth = len(path.relative_to(root).parts)
            result = run(command, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)
            data = json.loads(result.stdout)
            assert len(data["rows"]) > depth
            data["rows"] = data["rows"][:depth + 1]
            result.stdout = json.dumps(data).encode()
            return result

        monkeypatch.setattr(subprocess, "run", query_fixture)

    previous = None
    values = (b"PASSWORD=synthetic_prior", b"PASSWORD=synthetic_rotated")
    for generation, value in enumerate(values):
        key = keys / f"key-{generation}"
        archive = archives / f"archive-{generation}"
        destination = recovery / f"restored-{generation}"
        replacement = source / "replacement"
        with os.fdopen(os.open(replacement, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(value)
        replacement.replace(source / ".env")
        assert_private(source / ".env")
        backup.generate_key(key)
        assert backup.backup_config(source, [".env"], key, archive) == 1
        if previous:
            assert previous.read_bytes() != key.read_bytes()
            with pytest.raises(backup.ProtectedConfigError, match="authentication failed"):
                backup.restore_config(archive, previous, destination)
            assert not destination.exists()
        assert backup.restore_config(archive, key, destination) == 1
        assert_private(destination)
        for path in (key, archive, destination / ".env"):
            assert path.stat().st_nlink == 1
            assert_private(path)
        assert (destination / ".env").read_bytes() == value
        assert value not in archive.read_bytes()
        previous = key
    # Negative control on the final restored leaf, without changing its parent.
    restored = destination / ".env"
    if os.name == "nt":
        _broaden_acl(restored)
    else:
        restored.chmod(0o644)
    with pytest.raises(migration_precondition.MigrationRefused):
        migration_precondition.require_private_file(restored)
    output = capsys.readouterr()
    for value in values:
        assert value.decode() not in output.out + output.err + caplog.text
