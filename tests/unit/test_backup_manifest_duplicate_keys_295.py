"""Ambiguous archive metadata must be refused before restore boundaries."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cli import local_backup
from tests.unit.test_backup_fixture_receipts import RECEIPTS, capture_fixture

ROOT = Path(__file__).resolve().parents[2]


def _duplicate_manifest_archive(tmp_path, duplicate):
    archive = tmp_path / "archive"
    manifest = capture_fixture(archive, receipt_bytes=json.dumps(RECEIPTS).encode())
    raw = json.dumps(manifest)
    if duplicate == "schema_version":
        raw = '{"schema_version":1,' + raw[1:]
    else:
        checksum = manifest["files"]["database.dump"]
        raw = raw.replace(
            '"database.dump":',
            '"database.dump": "' + checksum + '", "database.dump":',
            1,
        )
    (archive / "manifest.json").write_text(raw, encoding="utf-8")
    return archive


@pytest.mark.parametrize("duplicate", ["schema_version", "files"])
def test_duplicate_manifest_keys_are_refused_before_restore(tmp_path, monkeypatch, duplicate):
    archive = _duplicate_manifest_archive(tmp_path, duplicate)
    for name in ("_compose", "_run", "_volumes", "_container", "_config", "_sql", "_wait_ready"):
        monkeypatch.setattr(local_backup, name,
                            lambda *args, _name=name, **kwargs: pytest.fail(f"{_name} reached"))
    for operation in (lambda: local_backup.verify_backup(archive),
                      lambda: local_backup.restore_backup(archive, "synthetic-restored", 18712)):
        with pytest.raises(local_backup.BackupError, match="Backup manifest is not valid JSON"):
            operation()


def test_verify_cli_refuses_duplicate_manifest_keys_without_echoing_metadata(tmp_path):
    archive = _duplicate_manifest_archive(tmp_path, "files")
    result = subprocess.run(
        [sys.executable, "-m", "cli.local_backup", "verify", "--archive", str(archive)],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "Backup refused: Backup manifest is not valid JSON\n"
    assert "database.dump" not in result.stderr
