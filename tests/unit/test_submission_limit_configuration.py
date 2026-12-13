"""MJ-REQ-275: bounded deployment settings reach actual admission consumers."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock, patch

import pytest

from apps.api.main import create_app, create_from_env
from services.applications.configuration import configured_submission_policy
from tests.unit.test_configuration_surface_sustain_276 import _public_settings
from workers import main as worker_main


KEYS = ("MJOBS_SUBMISSION_HOURLY_LIMIT", "MJOBS_SUBMISSION_DAILY_LIMIT",
        "MJOBS_SUBMISSION_COMPANY_LIMIT")
SCORE_KEY = "MJOBS_SUBMISSION_MINIMUM_MATCH_SCORE"
ROUTE_LIMIT_KEY = "MJOBS_SUBMISSION_MAX_APPLICATION_ROUTES_PER_CANONICAL_JOB"
LIMIT_KEYS = (*KEYS, ROUTE_LIMIT_KEY)


def test_defaults_preserve_existing_caps_and_external_submission_off():
    policy = configured_submission_policy({})
    assert (policy.hourly_limit, policy.daily_limit, policy.company_limit) == (3, 10, 1)
    assert policy.max_application_routes_per_canonical_job == 2
    assert (policy.minimum_match, policy.minimum_confidence) == (80, 80)
    assert policy.external_submissions_enabled is False


@pytest.mark.parametrize("name", LIMIT_KEYS)
@pytest.mark.parametrize("value", ("", "-1", "1.0", "1e2", "+1", " 1", "1 ",
                                    "true", "10001", "999999", "\u0661", None, True))
def test_invalid_values_fail_with_fixed_safe_diagnostic(name, value):
    with pytest.raises(ValueError, match=f"^{name}_INVALID$"):
        configured_submission_policy({name: value})


@pytest.mark.parametrize("value", ("101", "1000", "00101"))
def test_route_limit_rejects_values_above_bounded_maximum(value):
    with pytest.raises(ValueError, match=f"^{ROUTE_LIMIT_KEY}_INVALID$"):
        configured_submission_policy({ROUTE_LIMIT_KEY: value})


def test_boundary_caps_do_not_change_other_policy_gates():
    policy = configured_submission_policy(dict(zip(LIMIT_KEYS, ("0", "10000", "2", "100"))))
    assert (policy.hourly_limit, policy.daily_limit, policy.company_limit) == (0, 10000, 2)
    assert policy.max_application_routes_per_canonical_job == 100
    assert (policy.minimum_match, policy.minimum_confidence) == (80, 80)
    assert policy.external_submissions_enabled is False


@pytest.mark.parametrize(("value", "expected"), (
    ("0", 0), ("1", 1), ("73", 73), ("80", 80), ("100", 100), ("000", 0), ("080", 80)))
def test_minimum_match_accepts_only_bounded_ascii_integer_strings(value, expected):
    policy = configured_submission_policy({SCORE_KEY: value})
    assert policy.minimum_match == expected
    assert policy.minimum_confidence == 80
    assert (policy.hourly_limit, policy.daily_limit, policy.company_limit) == (3, 10, 1)
    assert policy.max_application_routes_per_canonical_job == 2
    assert policy.external_submissions_enabled is False


@pytest.mark.parametrize("value", (
    "", "-1", "101", "1000", "0000", "+80", "80.0", "8e1", "NaN", "Infinity",
    " 80", "80 ", "80\n", "\u0668\u0660", "\uff18\uff10", None, True, 80, 80.0,
    "private-invalid-canary"))
def test_invalid_minimum_match_has_fixed_diagnostic_without_echoing_value(value):
    with pytest.raises(ValueError) as failure:
        configured_submission_policy({SCORE_KEY: value})
    assert str(failure.value) == f"{SCORE_KEY}_INVALID"


@pytest.mark.parametrize(("configured", "expected"), ((None, 80), ("73", 73)))
def test_minimum_match_is_visible_in_nested_public_settings(tmp_path, configured, expected):
    environment = {} if configured is None else {SCORE_KEY: configured}
    with patch.dict(os.environ, environment, clear=True):
        settings = _public_settings(tmp_path)
    assert settings["submission_limits"] == {
        "hourly": 3, "daily": 10, "company": 1,
        "max_application_routes_per_canonical_job": 2,
        "minimum_match_score": expected}
    assert settings["external_submission_enabled"] is False


@pytest.mark.parametrize("name", (KEYS[0], ROUTE_LIMIT_KEY, SCORE_KEY))
def test_invalid_configuration_fails_before_worker_or_api_startup_effects(name):
    with patch.dict(os.environ, {name: "private-invalid-canary"}, clear=True), \
            patch("workers.main.Store") as store_factory, \
            patch("workers.main.Redis.from_url") as redis, \
            patch("workers.main.threading.Thread") as thread:
        with pytest.raises(ValueError, match=f"^{name}_INVALID$"):
            worker_main.main()
        store_factory.assert_not_called()
        redis.assert_not_called()
        thread.assert_not_called()
        store = Mock()
        with pytest.raises(ValueError, match=f"^{name}_INVALID$"):
            create_app(store, "http://127.0.0.1:1", Path("unused"))
        store.bind_workspace_mode.assert_not_called()


@pytest.mark.parametrize("name", (*LIMIT_KEYS, SCORE_KEY))
def test_public_api_factory_rejects_invalid_policy_before_constructing_store(name):
    with patch.dict(os.environ, {name: "private-invalid-canary"}, clear=True), \
            patch("apps.api.main.Store") as store_factory, \
            patch("apps.api.main.create_app") as app_factory:
        with pytest.raises(ValueError, match=f"^{name}_INVALID$"):
            create_from_env()
    store_factory.assert_not_called()
    app_factory.assert_not_called()


@pytest.mark.parametrize(("configured", "score"), (
    (None, None), (("0", "12", "2", "7"), "73"),
    (("", "12", "2", "4"), "80"), (("0", "12", "2", "3"), "")))
def test_compose_forwards_same_caps_to_api_and_all_workers(tmp_path, configured, score):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose CLI unavailable; parser and admission tests still run")
    available = subprocess.run([docker, "compose", "version", "--short"],
                               capture_output=True, text=True, timeout=10, check=False)
    if available.returncode != 0:
        pytest.skip("Docker Compose plugin unavailable; parser and admission tests still run")
    root = Path(__file__).resolve().parents[2]
    environment = {key: value for key, value in os.environ.items()
                   if key not in (*LIMIT_KEYS, SCORE_KEY)}
    environment.update(POSTGRES_PASSWORD="configuration-test-only",
                       MJOBS_CREDENTIAL_ENCRYPTION_KEY="configuration-test-only")
    expected = dict(zip(LIMIT_KEYS, configured or ("3", "10", "1", "2")))
    if configured is not None:
        environment.update(expected)
    expected[SCORE_KEY] = "80" if score is None else score
    if score is not None:
        environment[SCORE_KEY] = score
    env_file = tmp_path / "compose.env"
    env_file.write_text("", encoding="utf-8")
    result = subprocess.run(
        [docker, "compose", "--env-file", str(env_file), "-f", str(root / "compose.yml"),
         "config", "--format", "json"],
        env=environment, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        pytest.fail("Docker Compose configuration rendering failed", pytrace=False)
    try:
        services = json.loads(result.stdout)["services"]
    except (ValueError, KeyError, TypeError):
        pytest.fail("Docker Compose configuration output is invalid", pytrace=False)
    for name in ("api", "worker", "source-worker", "company-discovery-worker", "ai-worker", "document-worker"):
        assert {key: services[name]["environment"][key]
                for key in (*LIMIT_KEYS, SCORE_KEY)} == expected
    with patch.dict(os.environ, expected, clear=True):
        empty = next((key for key, value in expected.items() if value == ""), None)
        if empty is not None:
            with pytest.raises(ValueError, match=f"^{empty}_INVALID$"):
                _public_settings(tmp_path)
            return
        settings = _public_settings(tmp_path)
    assert settings["submission_limits"] == dict(zip(
        ("hourly", "daily", "company", "max_application_routes_per_canonical_job",
         "minimum_match_score"), map(int, expected.values())))
    assert settings["external_submission_enabled"] is False
