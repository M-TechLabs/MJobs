"""Historical startup readback on current token/lease-bound fixture ownership."""
import argparse
import json
import os
from unittest.mock import Mock

import pytest

from tools import dev_fixture_guard as guard

PROJECT = "mjobs-fixture-012345abcdef"
TOKEN = "a" * 32
EXPIRY = "9999999999"
IMAGE = "sha256:" + "c" * 64
ENDPOINT = "npipe:////./pipe/dockerdesktoplinuxengine"
CONTAINERS = ("1" * 64, "2" * 64, "3" * 64)


def environment():
    return {
        "COMPOSE_PROJECT_NAME": PROJECT,
        "MJOBS_DEV_GUARD_TOKEN": TOKEN,
        "MJOBS_DEV_GUARD_EXPIRES": EXPIRY,
        "DOCKER_HOST": ENDPOINT,
        "MJOBS_RECOVERY_DOCKER_ENDPOINT": ENDPOINT,
        "COMPOSE_FILE": os.pathsep.join(guard.compose_files(True)),
        "COMPOSE_ENV_FILES": str(guard.recovery_env_path(PROJECT)),
    }


def encoded(**updates):
    fields = dict(project=PROJECT, token=TOKEN, mode="recovery", service="api",
                  expiry=EXPIRY, pid="123", state="running", image=IMAGE,
                  exit_code="0", health="unhealthy", streak="2", exits="1,1,")
    fields.update(updates)
    return "|".join(fields.values())


def fake_docker(monkeypatch, rows, ids=None):
    calls = []
    ids = list(CONTAINERS[:len(rows)]) if ids is None else ids

    def docker(*args, **kwargs):
        calls.append((args, kwargs))
        assert kwargs["env"] == environment()
        assert kwargs["timeout"] == 5
        if args[:2] == ("ps", "-aq"):
            assert args == ("ps", "-aq", "--filter",
                            f"label={guard.PROJECT_LABEL}={PROJECT}")
            return " ".join(ids)
        assert args[:2] == ("inspect", "--format")
        template = args[2]
        assert ".Config.Env" not in template
        assert ".Output" not in template
        assert ".LogPath" not in template
        return rows[ids.index(args[3])]

    monkeypatch.setattr(guard, "docker", docker)
    return calls


def observe():
    return guard.startup_health_diagnostics(
        PROJECT, TOKEN, environment(), recovery_mode=True)


def test_recovered_readback_reports_only_owned_allowlisted_state(monkeypatch):
    calls = fake_docker(monkeypatch, [encoded()])
    rows = observe()
    assert rows == [{
        "service": "api", "state": "running", "image_id": IMAGE,
        "exit_code": 0, "health_status": "unhealthy",
        "health_exit_code": 1, "health_failing_streak": 2,
    }]
    payload = json.dumps(rows)
    for private in (PROJECT, TOKEN, ENDPOINT, '"pid"'):
        assert private not in payload
    assert len(calls) == 2


def test_healthy_services_and_successful_migration_are_omitted(monkeypatch):
    fake_docker(monkeypatch, [
        encoded(health="healthy", streak="0", exits="0,"),
        encoded(service="migrate", state="exited", pid="0",
                health="", streak="", exits="", exit_code="0"),
        encoded(service="redis", state="running", health="", streak="", exits=""),
    ])
    assert observe() == []


def test_failed_migration_is_reported_without_raw_failure_output(monkeypatch):
    fake_docker(monkeypatch, [
        encoded(service="migrate", state="exited", pid="0",
                health="", streak="", exits="", exit_code="1"),
    ])
    assert observe() == [{
        "service": "migrate", "state": "exited", "image_id": IMAGE,
        "exit_code": 1, "health_status": None,
        "health_exit_code": None, "health_failing_streak": None,
    }]


@pytest.mark.parametrize("change", [
    {"project": "mjobs-fixture-ffffffffffff"},
    {"token": "b" * 32}, {"mode": ""}, {"mode": "foreign"},
    {"service": "foreign-service"}, {"expiry": "9999999998"},
    {"pid": "0"}, {"pid": "-1"}, {"pid": "not-a-pid"},
    {"state": "exited", "pid": "123"},
    {"state": "unrecognized"}, {"image": "private-image-reference"},
    {"exit_code": "-1"}, {"exit_code": "256"}, {"exit_code": "x"},
    {"health": "private-health-state"}, {"streak": "-1"}, {"streak": "x"},
    {"exits": "256,"}, {"exits": "private-health-output,"},
    {"exits": "0," * 17}, {"health": "", "streak": "0"},
])
def test_foreign_or_malformed_inspection_never_becomes_diagnostic(monkeypatch, change):
    fake_docker(monkeypatch, [encoded(**change)])
    with pytest.raises(RuntimeError):
        observe()


def test_duplicate_or_excess_containers_are_rejected_before_inspection(monkeypatch):
    for ids in ([CONTAINERS[0], CONTAINERS[0]], ["f" * 64] * (len(guard.SERVICES) + 1)):
        calls = fake_docker(monkeypatch, [], ids=ids)
        with pytest.raises(RuntimeError):
            observe()
        assert len(calls) == 1


def test_duplicate_service_and_partial_valid_inventory_fail_closed(monkeypatch):
    fake_docker(monkeypatch, [encoded(), encoded(token="b" * 32)])
    with pytest.raises(RuntimeError):
        observe()
    fake_docker(monkeypatch, [encoded(), encoded()])
    with pytest.raises(RuntimeError):
        observe()


@pytest.mark.parametrize("change", [
    {"COMPOSE_PROJECT_NAME": "foreign"}, {"MJOBS_DEV_GUARD_TOKEN": "b" * 32},
    {"MJOBS_DEV_GUARD_EXPIRES": "bad"}, {"DOCKER_HOST": "tcp://remote.example:2375"},
    {"DOCKER_CONTEXT": "foreign"}, {"COMPOSE_FILE": "foreign.yml"},
    {"COMPOSE_ENV_FILES": "foreign.env"},
])
def test_invalid_recovery_context_is_rejected_before_docker(monkeypatch, change):
    docker = Mock(side_effect=AssertionError("Docker must not run"))
    monkeypatch.setattr(guard, "docker", docker)
    with pytest.raises((RuntimeError, ValueError)):
        guard.startup_health_diagnostics(
            PROJECT, TOKEN, {**environment(), **change}, recovery_mode=True)
    docker.assert_not_called()


def test_emitter_never_prints_unvalidated_error_text(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise RuntimeError("SYNTHETIC_PRIVATE_DETAIL")
    monkeypatch.setattr(guard, "startup_health_diagnostics", fail, raising=False)
    guard.emit_startup_health_diagnostics(
        PROJECT, TOKEN, environment(), recovery_mode=True)
    assert capsys.readouterr() == ("", "")


def test_startup_failure_keeps_original_error_and_cleanup_even_if_diagnostics_fail(
        monkeypatch):
    args = argparse.Namespace(command=["python"], recovery=True, build=False,
                              image_ref="fixture:owned", image_id=IMAGE,
                              docker_context="desktop-linux", max_fixtures=1,
                              ttl_minutes=1, port=18741)
    watchdog = Mock()
    watchdog.poll.return_value = None
    for name, replacement in {
        "validate_local_docker_context": Mock(return_value=("desktop-linux", ENDPOINT, {})),
        "validate_local_campaign_image": Mock(return_value=IMAGE),
        "containers": Mock(return_value=[]),
        "project_resources": Mock(return_value={}),
        "fixture_environment": Mock(return_value=environment()),
        "recovery_environment_file": Mock(),
        "spawn_watchdog": Mock(return_value=watchdog),
    }.items():
        monkeypatch.setattr(guard, name, replacement)
    cleanup = Mock()
    monkeypatch.setattr(guard, "cleanup", cleanup)
    monkeypatch.setattr(guard, "running_postgres_count", Mock(return_value=0))
    monkeypatch.setattr(guard.secrets, "token_hex", Mock(side_effect=["012345abcdef", TOKEN]))
    failure = RuntimeError("synthetic startup failure")
    monkeypatch.setattr(guard, "docker", Mock(side_effect=failure))
    diagnostic = Mock(side_effect=RuntimeError("synthetic diagnostic failure"))
    monkeypatch.setattr(guard, "emit_startup_health_diagnostics", diagnostic, raising=False)
    with pytest.raises(RuntimeError) as caught:
        guard.run(args)
    assert caught.value is failure
    diagnostic.assert_called_once_with(
        PROJECT, TOKEN, environment(), recovery_mode=True)
    cleanup.assert_called_once_with(
        PROJECT, TOKEN, env=environment(), recovery_mode=True)
    watchdog.terminate.assert_called_once()
