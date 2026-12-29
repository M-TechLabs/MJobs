"""Ambiguous fixture receipt histories must not be accepted as backup proof."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cli import local_backup
from tests.unit.test_backup_fixture_receipts import RECEIPTS, capture_fixture

ROOT = Path(__file__).resolve().parents[2]


def _duplicate_archive(tmp_path, duplicate):
    archive = tmp_path / "archive"
    manifest = capture_fixture(archive, receipt_bytes=json.dumps(RECEIPTS).encode())
    identity = "fictional-application"
    row = json.dumps(RECEIPTS[identity])
    if duplicate == "identity":
        raw = '{"' + identity + '":' + row + ',"' + identity + '":' + row + '}'
    else:
        raw = '{"' + identity + '":' + row[:-1] + ',"submission_count":1}}'
    receipt = archive / local_backup.RECEIPT_PATH
    receipt.write_text(raw, encoding="utf-8")
    manifest["files"][local_backup.RECEIPT_PATH] = local_backup.checksum(receipt)
    (archive / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive


@pytest.mark.parametrize("duplicate", ["identity", "field"])
def test_duplicate_receipt_keys_are_refused_even_with_matching_checksum(tmp_path, duplicate):
    archive = _duplicate_archive(tmp_path, duplicate)
    with pytest.raises(local_backup.BackupError, match="receipt snapshot is invalid"):
        local_backup.verify_backup(archive)


def test_verify_cli_refuses_duplicate_receipt_keys_without_echoing_private_data(tmp_path):
    archive = _duplicate_archive(tmp_path, "field")
    result = subprocess.run(
        [sys.executable, "-m", "cli.local_backup", "verify", "--archive", str(archive)],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "Backup refused: Fixture receipt snapshot is invalid\n"
    assert "fictional-application" not in result.stderr
    assert "MOCK-fictional" not in result.stderr


def test_restore_refuses_duplicate_receipts_before_any_runtime_boundary(tmp_path, monkeypatch):
    archive = _duplicate_archive(tmp_path, "identity")
    for name in ("_compose", "_run", "_volumes", "_container", "_config", "_sql",
                 "_wait_ready"):
        monkeypatch.setattr(
            local_backup, name,
            lambda *args, _name=name, **kwargs: pytest.fail(f"{_name} reached"),
        )
    with pytest.raises(local_backup.BackupError, match="receipt snapshot is invalid"):
        local_backup.restore_backup(archive, "synthetic-restored", 18712)
