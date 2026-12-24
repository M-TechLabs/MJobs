"""Product API coverage for bounded diagnostic reruns and hard preemption."""
import os
from pathlib import Path
import tempfile
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from apps.api.agent_diagnostics import create_agent_diagnostics_router
from apps.api.main import create_app
from packages.persistence.store import Store
from services.agents.registry import AgentTool, ToolClass, ToolRegistry
from services.agents.traces import read_agent_trace
from tests.integration.test_spine import PROFILE


class _Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    value: str


class _Response(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    value: str


class _CollectionResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    items: list[dict[str, str]]
    count: int


def _blocking_handler(args, context):
    context.consume_page()
    time.sleep(30)
    return {"value": args.value}


def _blocking_registry_factory(_store):
    registry = ToolRegistry()
    registry.register(AgentTool(
        name="read_value", description="Read a synthetic value", classification=ToolClass.READ,
        input_model=_Request, output_model=_Response, handler=_blocking_handler,
    ))
    return registry


def _collection_handler(_args, context):
    context.consume_page()
    return {"items": [{"id": "fixture-job", "title": "Synthetic role"}], "count": 1}


def _collection_registry_factory(_store):
    registry = ToolRegistry()
    registry.register(AgentTool(
        name="read_collection", description="Read a synthetic collection", classification=ToolClass.READ,
        input_model=_Request, output_model=_CollectionResponse, handler=_collection_handler,
    ))
    return registry


class _DelayedCollectionRegistryFactory:
    """Delay only the spawned diagnostic worker's cold startup."""

    def __init__(self, parent_pid: int, delay_seconds: float):
        self.parent_pid = parent_pid
        self.delay_seconds = delay_seconds

    def __call__(self, store):
        if os.getpid() != self.parent_pid:
            time.sleep(self.delay_seconds)
        return _collection_registry_factory(store)


class AgentDiagnosticsApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Store(f"sqlite:///{(Path(self.directory.name) / 'diagnostics-api.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def client(self, registry_factory=None):
        app = FastAPI()
        app.include_router(create_agent_diagnostics_router(
            self.store, registry_factory=registry_factory,
        ))
        return TestClient(app)

    def test_product_entrypoint_runs_bounded_diagnostic_slice(self):
        with self.client() as client:
            response = client.post("/agents/diagnostics", json={
                "profile_id": "fixture",
                "task": "resume_tailor",
                "calls": [{"name": "read_profile_context", "arguments": {
                    "requested_paths": ["name"],
                }}],
                "max_attempts": 2,
                "max_duration_ms": 1_000,
            })

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["attempt_count"], 2)
        self.assertEqual(result["max_attempts"], 2)
        self.assertFalse(result["agreement"])
        self.assertEqual(result["correctness"], "NOT_ESTABLISHED")
        self.assertEqual(result["interpretation"], "AGREEMENT_IS_NOT_CORRECTNESS")
        self.assertEqual(len(result["attempts"]), 2)
        for attempt in result["attempts"]:
            trace = read_agent_trace(self.store, attempt["run_id"])
            self.assertEqual(trace["terminal"]["stop_reason"], "COMPLETED")
            self.assertEqual(trace["diagnostic"]["id"], result["diagnostic_id"])

    def test_blocked_synchronous_handler_is_terminated_and_terminal_is_durable(self):
        started = time.monotonic()
        with self.client(_blocking_registry_factory) as client:
            response = client.post("/agents/diagnostics", json={
                "profile_id": "fixture",
                "task": "resume_tailor",
                "calls": [{"name": "read_value", "arguments": {"value": "synthetic"}}],
                "max_attempts": 2,
                "max_duration_ms": 1_200,
                "max_pages": 1,
            })
        elapsed = time.monotonic() - started

        self.assertEqual(response.status_code, 200, response.text)
        self.assertLess(elapsed, 5)
        result = response.json()
        self.assertEqual(result["attempt_count"], 1)
        attempt = result["attempts"][0]
        self.assertEqual((attempt["state"], attempt["stop_reason"]),
                         ("LIMIT_REACHED", "TIME_BUDGET_EXHAUSTED"))
        trace = read_agent_trace(self.store, attempt["run_id"])
        self.assertEqual(trace["terminal"]["state"], "LIMIT_REACHED")
        self.assertEqual(trace["terminal"]["stop_reason"], "TIME_BUDGET_EXHAUSTED")
        self.assertTrue(trace["terminal"]["hard_preempted"])
        self.assertLessEqual(trace["terminal"]["budget_consumed_ms"], 1_400)
        self.assertEqual(trace["terminal"]["pages_consumed"], 1)
        self.assertEqual(trace["diagnostic"]["id"], result["diagnostic_id"])

    def test_product_entrypoint_checks_collection_count_tail_and_shape(self):
        with self.client(_collection_registry_factory) as client:
            response = client.post("/agents/diagnostics", json={
                "profile_id": "fixture",
                "task": "resume_tailor",
                "calls": [{"name": "read_collection", "arguments": {"value": "fixture"}}],
                "max_attempts": 2,
                "max_duration_ms": 1_000,
                "max_pages": 1,
                "collection_contract": {
                    "items_key": "items",
                    "count_key": "count",
                    "expected_count": 1,
                    "tail_key": "id",
                    "expected_tail": "fixture-job",
                    "required_item_fields": ["id", "title"],
                },
            })

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["attempt_count"], 2)
        for attempt in result["attempts"]:
            trace = read_agent_trace(self.store, attempt["run_id"])
            self.assertEqual(trace["terminal"]["state"], "COMPLETED", trace["terminal"])
            self.assertEqual(
                trace["terminal"]["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED",
                trace["terminal"],
            )
            self.assertEqual(trace["terminal"]["collection_result"], {
                "code": "OUTPUT_VALID", "observed_count": 1, "tail_matches": True,
            }, trace["terminal"])
            self.assertEqual(trace["terminal"]["pages_consumed"], 1)

    def test_cold_worker_startup_does_not_spend_diagnostic_execution_budget(self):
        registry_factory = _DelayedCollectionRegistryFactory(os.getpid(), 2.3)
        with self.client(registry_factory) as client:
            response = client.post("/agents/diagnostics", json={
                "profile_id": "fixture",
                "task": "resume_tailor",
                "calls": [{"name": "read_collection", "arguments": {"value": "fixture"}}],
                "max_attempts": 2,
                "max_duration_ms": 1_000,
                "max_pages": 1,
                "collection_contract": {
                    "items_key": "items",
                    "count_key": "count",
                    "expected_count": 1,
                    "tail_key": "id",
                    "expected_tail": "fixture-job",
                    "required_item_fields": ["id", "title"],
                },
            })

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["attempt_count"], 2)
        for attempt in result["attempts"]:
            trace = read_agent_trace(self.store, attempt["run_id"])
            terminal = trace["terminal"]
            self.assertEqual(terminal["state"], "COMPLETED", terminal)
            self.assertEqual(terminal["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED", terminal)
            self.assertEqual(terminal["collection_result"], {
                "code": "OUTPUT_VALID", "observed_count": 1, "tail_matches": True,
            }, terminal)
            self.assertEqual(terminal["pages_consumed"], 1, terminal)

    def test_invalid_task_and_non_read_tool_calls_are_rejected(self):
        with self.client() as client:
            invalid_task = client.post("/agents/diagnostics", json={
                "profile_id": "fixture", "task": "unapproved_task",
                "calls": [{"name": "read_profile_context", "arguments": {
                    "requested_paths": ["skills"],
                }}], "max_attempts": 2, "max_duration_ms": 1_000,
            })
            side_effect = client.post("/agents/diagnostics", json={
                "profile_id": "fixture", "task": "resume_tailor",
                "calls": [{"name": "set_job_disposition", "arguments": {
                    "job_id": "fixture", "disposition": "SAVED",
                }}], "max_attempts": 2, "max_duration_ms": 1_000,
            })

        self.assertEqual(invalid_task.status_code, 422)
        self.assertEqual(side_effect.status_code, 422)

    def test_create_app_mounts_diagnostic_entrypoint(self):
        app = create_app(
            self.store, "http://127.0.0.1:1", self.directory.name,
            operation_mode="FIXTURE",
        )
        self.assertIn("/agents/diagnostics", app.openapi()["paths"])


if __name__ == "__main__":
    unittest.main()
