"""Ambiguous backup metadata must be refused before restore boundaries."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import subprocess
import sys

import httpx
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


def test_restore_cli_refuses_duplicate_runtime_configuration_without_echoing_values(
        tmp_path):
    archive = _runtime_archive(tmp_path, _duplicate_runtime_raw("settings"))
    result = subprocess.run(
        [sys.executable, "-m", "cli.local_backup", "restore", "--archive", str(archive),
         "--target-project", "synthetic-restored", "--port", "18712"],
        cwd=local_backup.ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == (
        "Restore failed: Backup runtime configuration is not valid JSON. "
        "A new target may be partial; preserve it for diagnosis.\n"
    )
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


def _progress_document():
    return {
        "current_phase": "M3_VERIFIED",
        "completed_steps": ["Step 1"],
        "files_added": ["file1.txt"],
        "files_modified": ["file2.txt"],
        "tests_completed": ["test 1"],
        "tests_remaining": ["test 2"],
        "migrations_applied": [],
        "live_integrations_tested": [],
        "known_errors": [],
        "known_limitations": [],
        "last_safe_checkpoint": "git:abc1234",
    }


def test_duplicate_progress_file_metadata_is_refused_before_runtime(tmp_path, monkeypatch):
    raw = json.dumps(_progress_document())
    raw = '{"current_phase":"M3_VERIFIED",' + raw[1:]
    progress_path = tmp_path / "progress.json"
    progress_path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="Implementation progress file is corrupt"):
        compose_recovery.validate_implementation_progress(str(progress_path))
    baseline = {
        "profile_id": "synthetic-profile", "application_id": "synthetic-app",
        "operation_id": "synthetic-operation", "request_id": "synthetic-request",
        "external_submission_enabled": False,
        "confirmation": {"application_id": "synthetic-app", "receipt": "MOCK-synthetic",
                         "submission_count": 1},
        "implementation_progress": str(progress_path),
    }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    monkeypatch.setattr(compose_recovery, "preflight_recovery_targets",
                        lambda *args, **kwargs: pytest.fail("preflight reached"))
    with pytest.raises(ValueError, match="Implementation progress file is corrupt"):
        compose_recovery.run(baseline_path, tmp_path / "evidence",
                             "mjobs-fixture-012345abcdef", 18700)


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


class _RawResponse:
    def __init__(self, raw, status_code=200):
        self.raw = raw
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError("unexpected failed response")

    def json(self, **kwargs):
        return json.loads(self.raw, **kwargs)


class _StubClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def request(self, method, path, **kwargs):
        self.calls.append((method, path))
        return self.responses[path]


RECOVERY_BASELINE = {
    "profile_id": "synthetic-profile",
    "application_id": "synthetic-app",
    "operation_id": "synthetic-operation",
    "request_id": "synthetic-request",
    "external_submission_enabled": False,
    "confirmation": {"application_id": "synthetic-app", "receipt": "MOCK-synthetic",
                     "submission_count": 1},
}


@pytest.mark.parametrize(
    "endpoint,raw",
    [
        ("application",
         '{"state":"FAILED","state":"CONFIRMED",'
         '"confirmation":{"application_id":"synthetic-app","receipt":"MOCK-synthetic",'
         '"submission_count":1}}'),
        ("operation", '{"state":"FAILED","state":"COMPLETED"}'),
        ("mock-run",
         '{"state":"COMPLETED","operation_id":"synthetic-operation",'
         '"external_submission_enabled":true,"external_submission_enabled":false}'),
    ],
)
def test_recovered_application_readback_refuses_duplicate_keys(endpoint, raw):
    prefix = "/profiles/synthetic-profile/applications/synthetic-app"
    responses = {
        prefix: _RawResponse(json.dumps({
            "state": "CONFIRMED",
            "confirmation": RECOVERY_BASELINE["confirmation"],
        })),
        "/operations/synthetic-operation": _RawResponse('{"state":"COMPLETED"}'),
        prefix + "/mock-runs/synthetic-request": _RawResponse(json.dumps({
            "state": "COMPLETED",
            "operation_id": "synthetic-operation",
            "external_submission_enabled": False,
        })),
    }
    target = {
        "application": prefix,
        "operation": "/operations/synthetic-operation",
        "mock-run": prefix + "/mock-runs/synthetic-request",
    }[endpoint]
    responses[target] = _RawResponse(raw)
    client = _StubClient(responses)

    def request(method, path, **kwargs):
        return compose_recovery._request_json(client, method, path, **kwargs)

    with pytest.raises(ValueError, match="Duplicate JSON key"):
        compose_recovery.verify_recovered_application(request, RECOVERY_BASELINE)
    assert client.calls[-1] == ("GET", target)


def test_recovered_receipt_metadata_readback_is_unambiguous():
    valid = json.dumps({"application_id": "synthetic-app", "receipt": "MOCK-synthetic",
                        "submission_count": 1})
    assert compose_recovery._decode_recovered_receipt(valid) == {
        "application_id": "synthetic-app", "receipt": "MOCK-synthetic", "submission_count": 1,
    }
    duplicate = ('{"application_id":"synthetic-app","receipt":"MOCK-synthetic",'
                 '"submission_count":1,"submission_count":2}')
    with pytest.raises(RuntimeError,
                       match="Recovered fixture receipt metadata is ambiguous or invalid"):
        compose_recovery._decode_recovered_receipt(duplicate)


def test_recovered_receipt_program_preserves_duplicate_keys_for_strict_decode(monkeypatch):
    import urllib.request

    duplicate = ('{"application_id":"synthetic-app","receipt":"MOCK-synthetic",'
                 '"submission_count":1,"submission_count":2}').encode("utf-8")
    calls = []

    class _Response:
        def read(self):
            return duplicate

    def urlopen(url, timeout=None):
        calls.append((url, timeout))
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(compose_recovery.sys, "argv",
                        ["synthetic-recovered-receipt", "synthetic-app"])
    output = io.StringIO()
    with redirect_stdout(output):
        exec(compose_recovery._RECOVERED_RECEIPT_PROGRAM, {})
    assert calls == [("http://mock:8090/ats/receipts/synthetic-app", 5)]
    assert output.getvalue() == duplicate.decode("utf-8")
    with pytest.raises(RuntimeError,
                       match="Recovered fixture receipt metadata is ambiguous or invalid"):
        compose_recovery._decode_recovered_receipt(output.getvalue())


class _ReadinessClock:
    def __init__(self, values):
        self.values = iter(values)
        self.sleeps = []

    def monotonic(self):
        return next(self.values, 10_000.0)

    def sleep(self, seconds):
        self.sleeps.append(seconds)


def _patch_readiness(monkeypatch, responses, values):
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        return io.BytesIO(responses[len(calls) - 1])

    monkeypatch.setattr(local_backup.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(local_backup, "time", _ReadinessClock(values))
    return calls


def test_ready_readback_accepts_unambiguous_ready_state(monkeypatch):
    calls = _patch_readiness(monkeypatch, [
        b'{"status":"ready"}',
        b'{"external_submission_enabled":false}',
    ], [0.0, 1.0])
    local_backup._wait_ready(18712)
    assert calls == [
        "http://127.0.0.1:18712/readiness",
        "http://127.0.0.1:18712/settings",
    ]


@pytest.mark.parametrize("responses", [
    [b'{"status":"not-ready","status":"ready"}'],
    [b'{"status":"ready"}',
     b'{"external_submission_enabled":true,"external_submission_enabled":false}'],
])
def test_ready_readback_refuses_duplicate_keys(monkeypatch, responses):
    calls = _patch_readiness(monkeypatch, responses, [0.0, 1.0, 200.0])
    with pytest.raises(local_backup.BackupError, match="did not become ready"):
        local_backup._wait_ready(18712)
    assert calls[0] == "http://127.0.0.1:18712/readiness"
    assert calls.count("http://127.0.0.1:18712/settings") <= 1


def test_service_state_metadata_refuses_duplicate_keys(monkeypatch):
    monkeypatch.setattr(local_backup, "_compose", lambda *args, **kwargs: (
        b'{"Service":"api","State":"exited","State":"running"}\n'))
    with pytest.raises(local_backup.BackupError, match="Project services could not be inspected"):
        local_backup._service_states("synthetic", {})


def test_restored_persistence_readback_refuses_duplicate_keys():
    from cli import local_persistence_acceptance as persistence

    class _Client:
        def get(self, path):
            assert path == "/settings"
            return _RawResponse('{"mode":"LOCAL_FIRST","mode":"FIXTURE"}')

    with pytest.raises(ValueError, match="Duplicate JSON key in persistence readback"):
        persistence.observe_http(_Client(), {
            "profile_id": "synthetic-profile", "application_id": "synthetic-app",
        })


def test_acceptance_journey_runtime_metadata_duplicate_keys_are_refused():
    from cli import acceptance_journey as journey

    with pytest.raises(ValueError, match="Duplicate JSON key"):
        journey._decode_json(b'{"source":"synthetic-a","source":"synthetic-b"}')


def test_acceptance_journey_artifact_duplicate_keys_are_refused(tmp_path):
    from cli import acceptance_journey as journey

    path = tmp_path / "recovery-baseline.json"
    path.write_bytes(b'{"profile_id":"synthetic-a","profile_id":"synthetic-b"}')
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        journey._read_artifact(path)


def test_acceptance_journey_recapture_refuses_duplicate_readback_keys(monkeypatch):
    from cli import acceptance_journey as journey

    def handle(request):
        return httpx.Response(
            200,
            content=('{"id":"synthetic-app","job_id":"synthetic-job",'
                     '"route_id":"synthetic-route","target":"OTHER","target":"MOCK"}'),
            headers={"content-type": "application/json"},
        )

    client = httpx.Client(base_url="http://127.0.0.1:18777",
                          transport=httpx.MockTransport(handle))
    monkeypatch.setattr(journey.httpx, "Client", lambda *args, **kwargs: client)
    monkeypatch.setattr(journey.recovery, "collect_baseline_job_inventory",
                        lambda *args, **kwargs: {})
    monkeypatch.setattr(journey.persistence, "observe_http",
                        lambda *args, **kwargs: {})
    monkeypatch.setattr(journey, "_validate_recaptured_baseline",
                        lambda original, updated: updated)
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        journey.recapture_public_baseline(
            {"profile_id": "synthetic-profile", "application_id": "synthetic-app"},
            {"selected_application_job_id": "synthetic-job",
             "selected_application_route_id": "synthetic-route"},
            {"base_url": "http://127.0.0.1:18777"},
        )


def test_acceptance_journey_recovery_readbacks_refuse_duplicate_keys(monkeypatch):
    from cli import acceptance_journey as journey

    def handle(request):
        return httpx.Response(
            200,
            content=('{"state":"FAILED","state":"CONFIRMED",'
                     '"confirmation":{"application_id":"synthetic-app",'
                     '"receipt":"MOCK-synthetic","submission_count":1}}'),
            headers={"content-type": "application/json"},
        )

    client = httpx.Client(base_url="http://127.0.0.1:18777",
                          transport=httpx.MockTransport(handle))
    monkeypatch.setattr(journey.httpx, "Client", lambda *args, **kwargs: client)
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        journey.observe_recovery_readbacks(
            {"base_url": "http://127.0.0.1:18777"},
            {"profile_id": "synthetic-profile", "application_id": "synthetic-app",
             "operation_id": "synthetic-operation", "request_id": "synthetic-request",
             "confirmation": {"application_id": "synthetic-app",
                              "receipt": "MOCK-synthetic", "submission_count": 1}},
        )


def test_acceptance_monitoring_recovery_artifact_refuses_duplicate_keys(tmp_path):
    from cli import acceptance_monitoring
    from cli import local_persistence_acceptance as persistence
    from cli.compose_recovery import RECOVERY_RESTART_SERVICES

    target = {
        "project_name": "mjobs-fixture-012345abcdef",
        "port": 18700,
        "profile": "fixture",
        "services": list(RECOVERY_RESTART_SERVICES),
        "project_directory": str(acceptance_monitoring.ROOT),
        "compose_files": [str(acceptance_monitoring.ROOT / "compose.yml")],
        "compose_config_files_label": str(acceptance_monitoring.ROOT / "compose.yml"),
    }
    health = {name: {"status": "running", "health": "healthy"}
              for name in RECOVERY_RESTART_SERVICES}
    raw = {
        "result": "PASS",
        "timestamp": "2026-12-28T00:00:00+00:00",
        "external_submission_enabled": False,
        "application_id": "synthetic-app",
        "compose_target": target,
        "container_health": {"before": health, "after": health},
        "actions": [{
            "action": ("All services restarted; original application, operation and "
                       "independent receipt survived without another submission"),
            "result": "PASS",
        }],
        "local_persistence": {"result": "PASS", "domains": list(persistence.DOMAINS)},
        "public_job_inventory_recovery": {"result": "PASS", "sha256": "a" * 64},
    }
    encoded = json.dumps(raw).replace(
        '"result": "PASS"', '"result": "FAIL", "result": "PASS"', 1,
    ).encode()
    path = tmp_path / "compose-recovery.json"
    path.write_bytes(encoded)
    receipt = {
        "recovery_artifact_path": str(path),
        "recovery_artifact_sha256": hashlib.sha256(encoded).hexdigest(),
        "compose_target": target,
        "completed_at_utc": raw["timestamp"],
        "application_id": "synthetic-app",
    }
    baseline = {
        "application_id": "synthetic-app",
        "job_inventory": {"schema_version": 3,
                          "sha256": raw["public_job_inventory_recovery"]["sha256"]},
    }
    with pytest.raises(acceptance_monitoring.MonitoringAcceptanceError,
                       match="MONITOR_RECOVERY_ARTIFACT_INVALID"):
        acceptance_monitoring._validate_recovery_artifact(
            receipt, baseline, "http://127.0.0.1:18700")


def test_acceptance_monitoring_raw_request_refuses_duplicate_keys(tmp_path):
    from cli import acceptance_monitoring

    session = acceptance_monitoring._Session(
        "http://127.0.0.1:18700", {}, tmp_path / "evidence.json", "synthetic-run")
    session.raw = lambda *args, **kwargs: b'{"mode":"LOCAL_FIRST","mode":"FIXTURE"}'
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        session.request("GET", "/settings")


def test_compose_recovery_container_inspection_refuses_duplicate_keys(monkeypatch):
    labels = {
        "com.docker.compose.project": "mjobs-fixture-012345abcdef",
        "com.docker.compose.service": "api",
        "com.docker.compose.project.config_files":
            compose_recovery.expected_config_files_label(),
        "com.docker.compose.project.working_dir":
            str(compose_recovery.REPOSITORY_ROOT.resolve()),
    }
    encoded = json.dumps(labels)
    needle = '"com.docker.compose.project": "mjobs-fixture-012345abcdef"'
    encoded = encoded.replace(
        needle, '"com.docker.compose.project": "synthetic-other", ' + needle, 1,
    )
    monkeypatch.setattr(compose_recovery, "_run_bounded",
                        lambda *args, **kwargs: encoded + "|0|running")
    with pytest.raises(RuntimeError,
                       match="Project recovery container inspection was malformed"):
        compose_recovery.inspect_container(
            "mjobs-fixture-012345abcdef", "api", "synthetic-container")


def test_compose_recovery_redis_snapshot_refuses_duplicate_keys(monkeypatch):
    monkeypatch.setattr(
        compose_recovery, "compose",
        lambda *args, **kwargs: '{"queues": {"synthetic": 1}, "queues": {"synthetic": 2}}',
    )
    assert compose_recovery.capture_redis_snapshot(
        "mjobs-fixture-012345abcdef", 18703) == {
            "error": "Redis snapshot output was malformed",
        }


def test_compose_recovery_container_snapshot_refuses_duplicate_keys(monkeypatch):
    monkeypatch.setattr(
        compose_recovery, "compose",
        lambda *args, **kwargs: (
            '{"Service":"api","State":"exited","State":"running"}\n'),
    )
    assert compose_recovery.capture_container_snapshot(
        "mjobs-fixture-012345abcdef", 18703) == {
            "error": "Container snapshot output was malformed",
        }
