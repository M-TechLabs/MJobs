"""Compose and .env.example expose optional AI controls with safe defaults."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from services.ai import telemetry


ROOT = Path(__file__).resolve().parents[2]
RUNTIME_SERVICES = (
    "api",
    "worker",
    "scheduler",
    "source-worker",
    "company-discovery-worker",
    "ai-worker",
    "document-worker",
)
INTERPOLATED_DEFAULTS = {
    "MJOBS_AI_CONCURRENCY_GLOBAL": "${MJOBS_AI_CONCURRENCY_GLOBAL:-}",
    "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": "${MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS:-}",
    "MJOBS_AI_TASK_BUDGETS_USD": "${MJOBS_AI_TASK_BUDGETS_USD:-}",
    "MJOBS_AI_PROVIDER_BUDGETS_USD": "${MJOBS_AI_PROVIDER_BUDGETS_USD:-}",
    "MJOBS_AI_BUDGET_WARNING_THRESHOLD": "${MJOBS_AI_BUDGET_WARNING_THRESHOLD:-0.8}",
    "MJOBS_AI_RATE_LIMIT_GLOBAL": "${MJOBS_AI_RATE_LIMIT_GLOBAL:-}",
    "MJOBS_AI_RATE_LIMIT_OLLAMA": "${MJOBS_AI_RATE_LIMIT_OLLAMA:-}",
    "MJOBS_AI_RATE_LIMIT_OPENAI": "${MJOBS_AI_RATE_LIMIT_OPENAI:-}",
    "MJOBS_AI_RATE_LIMIT_LOCAL": "${MJOBS_AI_RATE_LIMIT_LOCAL:-}",
    "MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE": "${MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE:-}",
    "MJOBS_AI_RATE_LIMIT_AZURE_OPENAI": "${MJOBS_AI_RATE_LIMIT_AZURE_OPENAI:-}",
    "MJOBS_AI_RATE_WINDOW_SECONDS": "${MJOBS_AI_RATE_WINDOW_SECONDS:-60}",
    "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "${MJOBS_AI_SHARED_ADMISSION_REQUIRED:-false}",
}
SAFE_RENDERED_DEFAULTS = {
    "MJOBS_AI_CONCURRENCY_GLOBAL": "",
    "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": "",
    "MJOBS_AI_TASK_BUDGETS_USD": "",
    "MJOBS_AI_PROVIDER_BUDGETS_USD": "",
    "MJOBS_AI_BUDGET_WARNING_THRESHOLD": "0.8",
    "MJOBS_AI_RATE_LIMIT_GLOBAL": "",
    "MJOBS_AI_RATE_LIMIT_OLLAMA": "",
    "MJOBS_AI_RATE_LIMIT_OPENAI": "",
    "MJOBS_AI_RATE_LIMIT_LOCAL": "",
    "MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE": "",
    "MJOBS_AI_RATE_LIMIT_AZURE_OPENAI": "",
    "MJOBS_AI_RATE_WINDOW_SECONDS": "60",
    "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "false",
}


def _env_example_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, raw = stripped.split("=", 1)
        assert name not in values, f"duplicate .env.example setting {name}"
        values[name] = raw
    return values


def _render_compose(environment: dict[str, str], *extra: str) -> dict:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose CLI is unavailable")
    rendered = subprocess.run(
        [docker, "compose", *extra, "-f", str(ROOT / "compose.yml"), "config", "--format", "json"],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(rendered.stdout)


def _safe_defaults_engine(environment: dict[str, str]):
    with patch.dict(os.environ, environment, clear=True), \
            patch.object(telemetry, "_DEFAULT_ENGINE", None):
        return telemetry.get_default_telemetry_engine()


def _engine_state(engine) -> dict[str, object]:
    gates = engine.get_budget_gates()
    return {
        "global_concurrency_limit": engine.global_concurrency_limit,
        "provider_concurrency_limits": engine.provider_concurrency_limits,
        "global_request_rate_limit": engine.global_request_rate_limit,
        "provider_request_rate_limits": engine.provider_request_rate_limits,
        "rate_window_seconds": engine.rate_window_seconds,
        "budget_warning_threshold": engine.budget_warning_threshold,
        "task_budget_ceilings_usd": engine.task_budget_ceilings_usd,
        "provider_budget_ceilings_usd": engine.provider_budget_ceilings_usd,
        "shared_admission": engine.shared_admission,
        "shared_admission_required": engine.shared_admission_required,
        "gates": gates,
    }


def test_compose_forwards_ai_controls_through_shared_runtime_environment():
    compose = yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))
    runtime_environment = compose["x-runtime"]["environment"]
    for name, expression in INTERPOLATED_DEFAULTS.items():
        assert runtime_environment[name] == expression
    for service_name in RUNTIME_SERVICES:
        environment = compose["services"][service_name]["environment"]
        for name, expression in INTERPOLATED_DEFAULTS.items():
            assert environment[name] == expression, f"{service_name} is missing {name}"
    for service_name in ("migrate", "mock", "postgres", "redis"):
        environment = compose["services"][service_name].get("environment", {})
        for name in INTERPOLATED_DEFAULTS:
            assert name not in environment


def test_env_example_documents_safe_defaults_and_docs_names_all_settings():
    values = _env_example_values()
    for name, expected in SAFE_RENDERED_DEFAULTS.items():
        assert values[name] == expected
    docs = (
        ROOT / "services" / "ai" / "providers" / "AREA.md",
        ROOT / "docs" / "USER_TESTING.md",
    )
    for path in docs:
        text = path.read_text(encoding="utf-8")
        for name in INTERPOLATED_DEFAULTS:
            assert name in text, f"{name} is missing from {path.relative_to(ROOT)}"
    troubleshooting = (ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    assert "services/ai/providers/AREA.md" in troubleshooting


def test_rendered_compose_defaults_match_unset_engine_behavior(tmp_path):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose CLI is unavailable")
    environment = os.environ.copy()
    for name in SAFE_RENDERED_DEFAULTS:
        environment.pop(name, None)
    environment["POSTGRES_PASSWORD"] = "synthetic-compose-test-value"
    environment["MJOBS_CREDENTIAL_ENCRYPTION_KEY"] = "synthetic-base64-test-key"
    env_file = tmp_path / "compose.env"
    env_file.write_text("", encoding="utf-8")
    configuration = _render_compose(environment, "--env-file", str(env_file))
    for service_name in ("api", "ai-worker"):
        rendered = configuration["services"][service_name]["environment"]
        assert {name: rendered[name] for name in SAFE_RENDERED_DEFAULTS} == SAFE_RENDERED_DEFAULTS

    env_example = _env_example_values()
    assert {name: env_example[name] for name in SAFE_RENDERED_DEFAULTS} == SAFE_RENDERED_DEFAULTS
    api_defaults = {
        name: configuration["services"]["api"]["environment"][name]
        for name in SAFE_RENDERED_DEFAULTS
    }
    baseline = _safe_defaults_engine({})
    from_compose = _safe_defaults_engine(api_defaults)
    from_env_example = _safe_defaults_engine({
        name: env_example[name] for name in SAFE_RENDERED_DEFAULTS
    })
    try:
        baseline_state = _engine_state(baseline)
        assert _engine_state(from_compose) == baseline_state
        assert _engine_state(from_env_example) == baseline_state
        assert baseline_state == {
            "global_concurrency_limit": 8,
            "provider_concurrency_limits": {},
            "global_request_rate_limit": None,
            "provider_request_rate_limits": {},
            "rate_window_seconds": 60.0,
            "budget_warning_threshold": 0.8,
            "task_budget_ceilings_usd": {},
            "provider_budget_ceilings_usd": {},
            "shared_admission": None,
            "shared_admission_required": False,
            "gates": {
                "status": "AVAILABLE",
                "warning_threshold_ratio": 0.8,
                "enforcement_scope": "PROCESS_LOCAL_ONLY",
                "shared_admission_enabled": False,
                "task_ceilings": [],
                "provider_ceilings": [],
            },
        }
    finally:
        for name in SAFE_RENDERED_DEFAULTS:
            environment.pop(name, None)


def test_compose_overrides_flow_to_api_and_ai_worker(tmp_path):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose CLI is unavailable")
    overrides = {
        "MJOBS_AI_CONCURRENCY_GLOBAL": "4",
        "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": '{"openai-compatible": 2, "ollama": 1}',
        "MJOBS_AI_TASK_BUDGETS_USD": '{"job_scoring": 5.0}',
        "MJOBS_AI_PROVIDER_BUDGETS_USD": '{"openai-compatible": 10.0}',
        "MJOBS_AI_BUDGET_WARNING_THRESHOLD": "0.6",
        "MJOBS_AI_RATE_LIMIT_GLOBAL": "3",
        "MJOBS_AI_RATE_LIMIT_OLLAMA": "4",
        "MJOBS_AI_RATE_LIMIT_OPENAI": "5",
        "MJOBS_AI_RATE_LIMIT_LOCAL": "6",
        "MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE": "2",
        "MJOBS_AI_RATE_LIMIT_AZURE_OPENAI": "1",
        "MJOBS_AI_RATE_WINDOW_SECONDS": "30",
        "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "false",
    }
    environment = os.environ.copy()
    environment.update(overrides)
    environment["POSTGRES_PASSWORD"] = "synthetic-compose-test-value"
    environment["MJOBS_CREDENTIAL_ENCRYPTION_KEY"] = "synthetic-base64-test-key"
    env_file = tmp_path / "compose.env"
    env_file.write_text("", encoding="utf-8")
    configuration = _render_compose(environment, "--env-file", str(env_file))
    for service_name in ("api", "ai-worker"):
        rendered = configuration["services"][service_name]["environment"]
        assert {name: rendered[name] for name in overrides} == overrides
    migrate_environment = configuration["services"]["migrate"]["environment"]
    assert not set(overrides).intersection(migrate_environment)

    engine = _safe_defaults_engine(overrides)
    assert engine.global_concurrency_limit == 4
    assert engine.provider_concurrency_limits == {
        "openai-compatible": 2,
        "ollama": 1,
    }
    assert engine.global_request_rate_limit == 3
    assert engine.provider_request_rate_limits == {
        "ollama": 4,
        "openai": 5,
        "local": 6,
        "openai-compatible": 2,
        "azure-openai": 1,
    }
    assert engine.rate_window_seconds == 30.0
    assert engine.budget_warning_threshold == 0.6
    assert engine.task_budget_ceilings_usd == {"job_scoring": 5.0}
    assert engine.provider_budget_ceilings_usd == {"openai-compatible": 10.0}
    assert engine.shared_admission is None
    assert engine.shared_admission_required is False


def test_shared_admission_opt_in_reaches_telemetry_engine(tmp_path):
    database = tmp_path / "shared-admission.sqlite3"
    environment = {
        "MJOBS_DATABASE_URL": f"sqlite:///{database.as_posix()}",
        "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "true",
        "MJOBS_AI_TASK_BUDGETS_USD": '{"job_scoring": 5.0}',
    }
    engine = _safe_defaults_engine(environment)
    try:
        assert engine.shared_admission is not None
        assert engine.shared_admission_required is True
        assert engine.get_budget_gates()["enforcement_scope"] == "SHARED_ADMISSION_LEDGER_BUDGETS"
    finally:
        if engine.shared_admission is not None:
            engine.shared_admission.engine.dispose()


def test_concurrency_and_provider_rate_env_vars_and_invalid_values():
    valid = _safe_defaults_engine({
        "MJOBS_AI_CONCURRENCY_GLOBAL": "5",
        "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": '{"ollama": 1, "openai": 2, "local": 3}',
        "MJOBS_AI_RATE_LIMIT_OLLAMA": "10",
        "MJOBS_AI_RATE_LIMIT_OPENAI": "11",
        "MJOBS_AI_RATE_LIMIT_LOCAL": "12",
    })
    assert valid.global_concurrency_limit == 5
    assert valid.provider_concurrency_limits == {"ollama": 1, "openai": 2, "local": 3}
    assert valid.provider_request_rate_limits == {"ollama": 10, "openai": 11, "local": 12}

    for bad_value in ("not-json", '["ollama"]', '{"ollama": 0}', '{"ollama": true}'):
        with pytest.raises(ValueError, match="MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS"):
            _safe_defaults_engine({"MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": bad_value})

    with pytest.raises(ValueError, match="MJOBS_AI_CONCURRENCY_GLOBAL"):
        _safe_defaults_engine({"MJOBS_AI_CONCURRENCY_GLOBAL": "0"})
