"""Ambiguous backup metadata must be refused before restore boundaries."""
from contextlib import redirect_stderr
import hashlib
import io
import json
import subprocess
import sys

import pytest

from cli import backup_acceptance, compose_recovery, local_backup
from tests.unit.test_backup_config_snapshot import SAFE_SETTINGS

PRIVATE_SENTINEL = "synthetic-private-runtime-metadata"


def _runtime_archive(tmp_path, raw):
    archive = tmp_path / "archive"
    (archive / "documents").mkdir(parents=True)
    (archive / "configuration").mkdir()
    database = archive / "database.dump"
    database.write_bytes(b"synthetic-postgres-dump")
    compose = archive / "configuration" / "compose.yml"
    compose.write_bytes((local_backup.ROOT / "compose.yml").read_bytes())
    runtime = archive / "configuration" / "runtime.json"
    runtime.write_text(raw, encoding="utf-8")
    files = {
        name: hashlib.sha256(archive.joinpath(*name.split("/")).read_bytes()).hexdigest()
        for name in ("database.dump", "configuration/compose.yml", "configuration/runtime.json")
    }
    manifest = {
        "schema_version": 2,
        "source_project": "synthetic-source",
        "operation_mode": "PERSONAL",
        "alembic_revision": "synthetic-revision",
        "compose_sha256": hashlib.sha256(compose.read_bytes()).hexdigest(),
        "files": files,
    }
    (archive / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive


def _duplicate_runtime_raw(duplicate):
    settings = dict(SAFE_SETTINGS)
    raw = json.dumps({
        "schema_version": 1,
        "operation_mode": "PERSONAL",
        "settings": settings,
    })
    if duplicate == "top-level":
        return '{"schema_version":1,' + raw[1:]
    return raw.replace(
        '"MJOBS_OPERATION_MODE": "PERSONAL"',
        '"MJOBS_OPERATION_MODE": "PERSONAL", '
        '"MJOBS_OPERATION_MODE": "' + PRIVATE_SENTINEL + '"',
        1,
    )


@pytest.mark.parametrize("duplicate", ["top-level", "settings"])
def test_duplicate_runtime_configuration_keys_are_refused_even_with_matching_checksum(
        tmp_path, monkeypatch, duplicate):
    archive = _runtime_archive(tmp_path, _duplicate_runtime_raw(duplicate))
    for name in ("_compose", "_run", "_volumes", "_container", "_config", "_sql",
                 "_wait_ready"):
        monkeypatch.setattr(
            local_backup, name,
            lambda *args, _name=name, **kwargs: pytest.fail(f"{_name} reached"),
        )
    for operation in (lambda: local_backup.verify_backup(archive),
                      lambda: local_backup.restore_backup(
                          archive, "synthetic-restored", 18712)):
        with pytest.raises(local_backup.BackupError,
                           match="Backup runtime configuration is not valid JSON"):
            operation()


def test_verify_cli_refuses_duplicate_runtime_configuration_without_echoing_values(
        tmp_path):
    raw = json.dumps({
        "schema_version": 1,
        "operation_mode": "PERSONAL",
        "settings": SAFE_SETTINGS,
    })
    pair = '"' + PRIVATE_SENTINEL + '": "' + PRIVATE_SENTINEL + '"'
    raw = raw.replace(
        '"settings": {',
        '"settings": {' + pair + ', ' + pair + ', ',
        1,
    )
    archive = _runtime_archive(tmp_path, raw)
    result = subprocess.run(
        [sys.executable, "-m", "cli.local_backup", "verify", "--archive", str(archive)],
        cwd=local_backup.ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "Backup refused: Backup runtime configuration is not valid JSON\n"
    assert PRIVATE_SENTINEL not in result.stdout
    assert PRIVATE_SENTINEL not in result.stderr


@pytest.mark.parametrize("module_name", ["compose_recovery", "backup_acceptance"])
def test_duplicate_baseline_metadata_is_refused_before_runtime(module_name, tmp_path,
                                                               monkeypatch):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        '{"profile_id": "synthetic-profile", "profile_id": "synthetic-other"}',
        encoding="utf-8",
    )
    module = compose_recovery if module_name == "compose_recovery" else backup_acceptance
    monkeypatch.setattr(compose_recovery, "preflight_recovery_targets",
                        lambda *args, **kwargs: pytest.fail("preflight reached"))
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        if module_name == "compose_recovery":
            module.run(baseline, tmp_path / "evidence",
                       "mjobs-fixture-012345abcdef", 18700)
        else:
            module.run(baseline, tmp_path / "evidence",
                       "mjobs-fixture-012345abcdef", "mjobs-fixture-abcdef012345",
                       18700, tmp_path / "archive")


@pytest.mark.parametrize(
    "command,error_message",
    [("prepare-upload-permissions", "Restored upload permissions could not be prepared"),
     ("verify-documents", "Restored documents could not be verified")],
)
def test_stdin_manifest_duplicate_keys_are_refused_before_volume_access(
        command, error_message, monkeypatch):
    raw = '{"files": {"documents/synthetic.txt": "1"}, ' \
          '"files": {"documents/' + PRIVATE_SENTINEL + '.txt": "2"}}'
    output = io.StringIO()
    monkeypatch.setattr(local_backup.sys, "argv", ["local_backup", command])
    monkeypatch.setattr(local_backup.sys, "stdin", io.StringIO(raw))
    for name in ("prepare_restored_upload_permissions", "verify_document_tree"):
        monkeypatch.setattr(
            local_backup, name,
            lambda *args, _name=name, **kwargs: pytest.fail(f"{_name} reached"),
        )
    with pytest.raises(SystemExit) as failure, redirect_stderr(output):
        local_backup.main()
    assert failure.value.code == 2
    assert error_message in output.getvalue()
    assert PRIVATE_SENTINEL not in output.getvalue()


@pytest.mark.parametrize(
    "raw",
    ["synthetic-private-invalid-json",
     '{"files": {"documents/synthetic.txt": 3}}',
     '{"other": []}'],
)
def test_verify_documents_cli_rejects_malformed_manifest_without_echoing_input(
        raw, monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr(local_backup.sys, "argv",
                        ["local_backup", "verify-documents"])
    monkeypatch.setattr(local_backup.sys, "stdin", io.StringIO(raw))
    monkeypatch.setattr(local_backup, "verify_document_tree",
                        lambda *args, **kwargs: pytest.fail("verify reached"))
    with pytest.raises(SystemExit) as failure, redirect_stderr(output):
        local_backup.main()
    assert failure.value.code == 2
    assert "Restored documents could not be verified" in output.getvalue()
    assert PRIVATE_SENTINEL not in output.getvalue()
