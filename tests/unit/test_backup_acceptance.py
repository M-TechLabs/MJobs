"""Fresh-project proof cannot mutate arbitrary Compose projects."""
import json
import subprocess
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import patch

import pytest

from cli import backup_acceptance


@pytest.mark.parametrize("source,target", [
    ("mjobs-personal", "mjobs-fixture-0123456789ab"),
    ("mjobs-fixture-0123456789ab", "mjobs-personal"),
    ("mjobs-fixture-0123456789ab", "mjobs-fixture-0123456789ab"),
])
def test_unsafe_or_same_project_is_rejected_before_docker(source, target, tmp_path):
    with patch.object(backup_acceptance.recovery, "preflight_recovery_targets") as preflight:
        with pytest.raises(ValueError):
            backup_acceptance.run(tmp_path / "missing.json", tmp_path / "evidence.json",
                                  source, target, 18700, tmp_path / "backup")
        preflight.assert_not_called()


def test_occupied_target_is_rejected_before_stopping_source(tmp_path):
    baseline = {"profile_id": "fictional-profile", "application_id": "fictional-app",
                "operation_id": "fictional-operation", "request_id": "fictional-request",
                "external_submission_enabled": False,
                "confirmation": {"application_id": "fictional-app", "receipt": "MOCK-fictional",
                                 "submission_count": 1}}
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    with patch.object(backup_acceptance.recovery, "preflight_recovery_targets"), \
         patch.object(backup_acceptance.local_backup, "_config", return_value={}), \
         patch.object(backup_acceptance.local_backup, "_compose", return_value=b"occupied-target-container"), \
         patch.object(backup_acceptance.local_backup, "_volumes", return_value=[]), \
         patch.object(backup_acceptance.recovery, "compose") as mutate:
        with pytest.raises(backup_acceptance.local_backup.BackupError, match="already exists"):
            backup_acceptance.run(baseline_path, tmp_path / "evidence.json",
                                  "mjobs-fixture-0123456789ab", "mjobs-fixture-abcdef012345", 18700,
                                  tmp_path / "backup")
        mutate.assert_not_called()


def test_legacy_v2_job_inventory_is_rejected_before_backup_runtime_access(tmp_path):
    import json

    # A saturated v2 inventory is internally consistent but cannot prove completeness.
    rows = [{"job_id": f"legacy-job-{index:03d}", "canonical_sha256": "1" * 64,
             "source_copy_count": 1, "source_copies_sha256": "2" * 64}
            for index in range(200)]
    inventory = {"schema_version": 2, "profile_id": "fictional-profile",
                 "job_count": 200, "source_copy_count": 200, "jobs": rows,
                 "sha256": backup_acceptance.recovery._inventory_digest(rows)}
    baseline = {"profile_id": "fictional-profile", "application_id": "fictional-app",
                "operation_id": "fictional-operation", "request_id": "fictional-request",
                "external_submission_enabled": False, "job_inventory": inventory,
                "confirmation": {"application_id": "fictional-app", "receipt": "MOCK-fictional",
                                 "submission_count": 1}}
    baseline_path = tmp_path / "baseline-v2.json"
    baseline_text = json.dumps(baseline)
    baseline_path.write_text(baseline_text, encoding="utf-8")
    evidence_path = tmp_path / "evidence.json"
    archive = tmp_path / "backup"

    with (
        patch.object(backup_acceptance.recovery, "resolve_compose_files",
                     side_effect=AssertionError("Legacy inventory reached runtime")) as compose_files,
        patch.object(backup_acceptance.recovery, "preflight_recovery_targets") as preflight,
        patch.object(backup_acceptance.local_backup, "_config") as config,
        patch.object(backup_acceptance.local_backup, "_compose") as target,
        patch.object(backup_acceptance.local_backup, "_volumes") as volumes,
        patch.object(backup_acceptance.httpx, "Client") as client,
        patch.object(backup_acceptance.recovery, "compose") as mutate,
        patch.object(backup_acceptance, "run_public_cli") as archive_commands,
    ):
        with pytest.raises(
            ValueError, match="^Legacy public job inventory requires a fresh complete baseline$"
        ):
            backup_acceptance.run(
                baseline_path, evidence_path,
                "mjobs-fixture-0123456789ab", "mjobs-fixture-abcdef012345", 18700, archive,
            )
        for boundary in (compose_files, preflight, config, target, volumes,
                         client, mutate, archive_commands):
            boundary.assert_not_called()

    assert baseline_path.read_text(encoding="utf-8") == baseline_text
    assert not evidence_path.exists()
    assert not archive.exists()


@pytest.mark.parametrize("fault", [
    None, "wrong_target", "target_running", "target_writer_running", "new_source", "wrong_source", "drift",
])
def test_switchback_requires_original_route_and_inventory(fault, tmp_path, monkeypatch):
    backup = backup_acceptance
    recovery = backup.recovery
    persistence = backup.persistence
    source, target = "mjobs-fixture-0123456789ab", "mjobs-fixture-abcdef012345"
    port = 18700
    inventory = {"schema_version": 1, "domains": {
        name: {"count": 1, "sha256": f"{index:064x}"}
        for index, name in enumerate(persistence.DOMAINS, 1)
    }}
    baseline_path = tmp_path / "baseline.json"
    evidence_path = tmp_path / "evidence.json"
    baseline_path.write_text(json.dumps({
        "profile_id": "fictional-profile", "application_id": "fictional-app",
        "operation_id": "fictional-operation", "request_id": "fictional-request",
        "external_submission_enabled": False, "local_persistence": inventory,
        "confirmation": {"application_id": "fictional-app", "receipt": "MOCK-fictional",
                         "submission_count": 1},
    }), encoding="utf-8")

    active = source
    switched_back = False
    events = []

    def compose(project, _port, action, *args, **kwargs):
        nonlocal active, switched_back
        events.append((project, action, args))
        if action == "port":
            assert args == ("api", "8000")
            wrong_route = (fault == "wrong_target" and project == target
                           or fault == "wrong_source" and switched_back and project == source)
            return f"127.0.0.1:{port + int(wrong_route)}\n"
        if (action == "stop" and "api" in args and active == project
                and not (fault == "target_running" and project == target)):
            active = None
        if action == "start":
            assert active is None
            switched_back = any(event[1] == "receipt_recovery" for event in events)
            active = project
        assert action in {"port", "stop", "start"}, "Switchback must retain both projects"

    def targets(project, *_args, **_kwargs):
        assert active == project
        return {service: {"container_id": f"{project}-{service}" +
                          ("-replaced" if fault == "new_source" and switched_back else "")}
                for service in recovery.RECOVERY_RESTART_SERVICES}

    def inspect(project, service, container_id, **kwargs):
        assert container_id == f"{project}-{service}"
        assert kwargs["require_running"] is False
        return {"status": "running" if active == project else "exited"}

    def public_cli(command, *_args, **_kwargs):
        nonlocal active
        if command == "restore":
            assert active is None
            active = target
        return {"result": "PASS", "file_count": 1}

    def observe(*_args):
        assert active in {source, target}
        events.append((active, "readback", switched_back))
        readback = deepcopy(inventory)
        if switched_back and fault == "drift":
            readback["domains"]["postgresql"]["sha256"] = "f" * 64
        return readback

    def forbid_process(*_args, **_kwargs):
        raise AssertionError("Synthetic switchback must not create a child process")

    monkeypatch.setattr(subprocess, "Popen", forbid_process)
    monkeypatch.setattr(backup, "_require_local_docker", lambda: None)
    monkeypatch.setattr(recovery, "compose", compose)
    monkeypatch.setattr(recovery, "preflight_recovery_targets", targets)
    monkeypatch.setattr(recovery, "inspect_container", inspect)
    monkeypatch.setattr(recovery, "verify_recovered_application", lambda *_args: None)
    monkeypatch.setattr(recovery, "run", lambda *_args: events.append((target, "receipt_recovery", ())))
    monkeypatch.setattr(backup, "run_public_cli", public_cli)
    monkeypatch.setattr(backup.httpx, "Client", lambda **kwargs: nullcontext(object()))
    monkeypatch.setattr(backup.local_backup, "_config", lambda *_args: {})
    monkeypatch.setattr(backup.local_backup, "_compose", lambda *_args, **_kwargs: b"")
    monkeypatch.setattr(backup.local_backup, "_volumes", list)
    monkeypatch.setattr(backup.local_backup, "_service_states", lambda project, _env: {
        "migrate": "running" if fault == "target_writer_running" and project == target else "exited",
    })
    monkeypatch.setattr(backup.local_backup, "_wait_ready", lambda _port: None)
    monkeypatch.setattr(backup.local_backup, "verify_backup", lambda _archive: {
        "schema_version": 3, "files": {backup.local_backup.RECEIPT_PATH: "a" * 64},
    })
    monkeypatch.setattr(persistence, "observe_http", observe)
    for name in ("require_running_backup_refusal", "require_corrupt_restore_refusal",
                 "require_occupied_restore_refusal"):
        monkeypatch.setattr(persistence, name, lambda *_args: "PASS")

    args = (baseline_path, evidence_path, source, target, port, tmp_path / "archive")
    errors = {
        "wrong_target": "API route", "target_running": "did not stop", "target_writer_running": "did not stop",
        "new_source": "source containers changed", "wrong_source": "API route",
        "drift": "Persistence inventory changed: postgresql",
    }
    if fault:
        with pytest.raises((RuntimeError, ValueError), match=errors[fault]):
            backup.run(*args, verify_switchback=True)
        assert not evidence_path.exists()
        if fault in {"wrong_target", "target_running", "target_writer_running"}:
            assert not switched_back
        if fault == "wrong_target":
            assert (target, "readback", False) not in events
        if fault in {"new_source", "wrong_source"}:
            assert (source, "readback", True) not in events
        return

    evidence = backup.run(*args, verify_switchback=True)
    assert evidence["switchback"]["result"] == "PASS"
    assert evidence["switchback"]["inventory_sha256"] == persistence.digest(inventory)
    assert evidence["switchback"]["domains"] == list(persistence.DOMAINS)
    assert evidence == json.loads(evidence_path.read_text(encoding="utf-8"))
    services = recovery.RECOVERY_RESTART_SERVICES
    assert events.index((target, "receipt_recovery", ())) < events.index((target, "stop", services))
    assert events[-4] == (source, "start", services)
    assert events[-2:] == [(source, "readback", True), (source, "port", ("api", "8000"))]


@pytest.mark.parametrize("endpoint", ["tcp://fixture.invalid:2375", "unix:///var/run/docker.sock"])
def test_switchback_requires_local_engine(endpoint, monkeypatch):
    monkeypatch.setattr(backup_acceptance.os, "environ", {"DOCKER_HOST": endpoint})
    with patch.object(backup_acceptance.recovery, "_run_bounded",
                      side_effect=AssertionError("Explicit host should be validated without Docker")) as run:
        if endpoint.startswith("tcp:"):
            with pytest.raises(ValueError, match="local engine endpoint"):
                backup_acceptance._require_local_docker()
        else:
            backup_acceptance._require_local_docker()
    run.assert_not_called()


@pytest.mark.parametrize("endpoint", ["tcp://fixture.invalid:2375", "unix:///var/run/docker.sock"])
def test_switchback_refuses_competing_engine_selectors_before_docker(endpoint, monkeypatch):
    monkeypatch.setattr(backup_acceptance.os, "environ", {
        "DOCKER_HOST": endpoint, "DOCKER_CONTEXT": "fixture-local",
    })
    with (patch.object(backup_acceptance.recovery, "_run_bounded",
                       side_effect=AssertionError("Docker inspection reached before selector refusal")) as run,
          pytest.raises(ValueError, match="DOCKER_HOST and DOCKER_CONTEXT")):
        backup_acceptance._require_local_docker()
    run.assert_not_called()


@pytest.mark.parametrize("endpoint", ["npipe:////./pipe/docker_engine", "tcp://fixture.invalid:2375"])
def test_switchback_checks_selected_context_endpoint(endpoint, monkeypatch):
    monkeypatch.setattr(backup_acceptance.os, "environ", {"DOCKER_CONTEXT": "fixture-local"})
    with patch.object(backup_acceptance.recovery, "_run_bounded", return_value=endpoint) as inspect:
        if endpoint.startswith("tcp:"):
            with pytest.raises(ValueError, match="local engine endpoint"):
                backup_acceptance._require_local_docker()
        else:
            backup_acceptance._require_local_docker()
    inspect.assert_called_once()
    assert inspect.call_args.args[0][:3] == ["docker", "context", "inspect"]


@pytest.mark.parametrize("existing_evidence", [False, True])
def test_switchback_rejects_unproven_inputs_before_runtime(existing_evidence, tmp_path):
    baseline = {
        "profile_id": "fictional-profile", "application_id": "fictional-app",
        "operation_id": "fictional-operation", "request_id": "fictional-request",
        "external_submission_enabled": False,
        "confirmation": {"application_id": "fictional-app", "receipt": "MOCK-fictional",
                         "submission_count": 1},
    }
    evidence = tmp_path / "restore.json"
    if existing_evidence:
        baseline["local_persistence"] = {"schema_version": 1, "domains": {
            name: {"count": 1, "sha256": "a" * 64} for name in backup_acceptance.persistence.DOMAINS
        }}
        evidence.write_text("prior result", encoding="utf-8")
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(baseline), encoding="utf-8")
    message = "new evidence paths" if existing_evidence else "complete seven-domain baseline"
    with (patch.object(backup_acceptance, "_require_local_docker") as check_endpoint,
          pytest.raises(ValueError, match=message)):
        backup_acceptance.run(path, evidence, "mjobs-fixture-0123456789ab",
                              "mjobs-fixture-abcdef012345", 18700, tmp_path / "archive",
                              verify_switchback=True)
    check_endpoint.assert_not_called()
    if existing_evidence:
        assert evidence.read_text(encoding="utf-8") == "prior result"
    else:
        assert not evidence.exists()
