"""Fixture-only contract tests for bounded browser-like collection runs."""
from pathlib import Path
import json
import tempfile
import unittest

from pydantic import BaseModel, ConfigDict

from packages.persistence.store import Store
from services.agents.acceptance import CollectionContract, validate_collection_output
from services.agents.registry import AgentTool, AgentToolError, ToolClass, ToolRegistry
from services.agents.runtime import AgentRuntime, read_agent_trace
from tests.integration.test_spine import PROFILE


class CollectRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    marker: str


class CollectedItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str
    title: str


class CollectResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    items: list[CollectedItem]
    count: int | None


class AgentBrowserOutputContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        database = Path(self.directory.name) / "browser-output.db"
        self.store = Store(f"sqlite:///{database.as_posix()}")
        self.store.migrate()
        self.store.save_profile(dict(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def runtime(self, handler):
        registry = ToolRegistry()
        registry.register(AgentTool(
            "collect_items",
            "Collect synthetic browser output",
            ToolClass.READ,
            CollectRequest,
            CollectResponse,
            handler,
        ))
        return AgentRuntime(self.store, registry, profile_id="fixture", task="job_match")

    @staticmethod
    def contract():
        return CollectionContract(
            items_key="items",
            count_key="count",
            expected_count=2,
            tail_key="id",
            expected_tail="item-2",
            required_item_fields=("id", "title"),
        )

    def test_host_page_permits_and_verified_collection_are_persisted_value_free(self):
        observed_permits = []

        def collect(args, context):
            observed_permits.extend((context.consume_page(), context.consume_page()))
            return {
                "items": [
                    {"id": "item-1", "title": args.marker},
                    {"id": "item-2", "title": "private-tail-marker"},
                ],
                "count": 2,
            }

        result = self.runtime(collect).run(
            [{"name": "collect_items", "arguments": {"marker": "private-first-marker"}}],
            max_pages=2,
            collection_contract=self.contract(),
        )

        self.assertEqual(observed_permits, [1, 2])
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED")
        self.assertEqual(result["pages_consumed"], 2)
        self.assertEqual(result["collection_result"], {
            "code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True,
        })

        trace = read_agent_trace(self.store, result["run_id"])
        self.assertEqual(trace["run_limits"], {
            "step_limit": 20,
            "max_duration_ms": 30_000,
            "max_pages": 2,
            "success_artifact": "collection_output",
        })
        self.assertEqual(trace["terminal"]["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED")
        self.assertEqual(trace["terminal"]["pages_consumed"], 2)
        self.assertEqual(trace["terminal"]["collection_result"], result["collection_result"])
        encoded_trace = json.dumps(trace)
        self.assertNotIn("private-first-marker", encoded_trace)
        self.assertNotIn("private-tail-marker", encoded_trace)

    def test_incomplete_empty_unknown_and_malformed_outputs_fail_closed(self):
        cases = (
            (
                "early-truncation",
                {"items": [{"id": "item-1", "title": "sensitive-one"}], "count": 2},
                "COUNT_MISMATCH",
            ),
            ("empty-unknown", {"items": [], "count": None}, "COUNT_UNKNOWN"),
            (
                "tail-mismatch",
                {
                    "items": [
                        {"id": "item-1", "title": "sensitive-one"},
                        {"id": "wrong-tail", "title": "sensitive-two"},
                    ],
                    "count": 2,
                },
                "TAIL_MISMATCH",
            ),
        )

        for marker, output, expected_code in cases:
            with self.subTest(marker=marker):
                result = self.runtime(lambda args, context, value=output: value).run(
                    [{"name": "collect_items", "arguments": {"marker": marker}}],
                    max_pages=1,
                    collection_contract=self.contract(),
                )

                self.assertEqual(result["state"], "OUTPUT_UNVERIFIED")
                self.assertEqual(result["stop_reason"], expected_code)
                trace = read_agent_trace(self.store, result["run_id"])
                self.assertEqual(trace["terminal"]["state"], "OUTPUT_UNVERIFIED")
                self.assertEqual(trace["terminal"]["stop_reason"], expected_code)
                self.assertIsInstance(trace["terminal"]["budget_consumed_ms"], int)
                self.assertEqual(trace["terminal"]["pages_consumed"], 0)
                self.assertNotIn("sensitive-one", json.dumps(trace))
                self.assertNotIn("sensitive-two", json.dumps(trace))

    def test_tail_marker_requires_the_same_supported_type(self):
        contract = CollectionContract(items_key="items", tail_key="id", expected_tail=1)
        for observed in (True, 1.0, "1", None):
            with self.subTest(observed_type=type(observed).__name__):
                result = validate_collection_output({"items": [{"id": observed}]}, contract)
                self.assertEqual((result.code, result.tail_matches), ("TAIL_MISMATCH", False))

        self.assertEqual(
            validate_collection_output({"items": [{"id": 1}]}, contract).code,
            "OUTPUT_VALID",
        )
        string_contract = CollectionContract(items_key="items", tail_key="id", expected_tail="1")
        self.assertEqual(
            validate_collection_output({"items": [{"id": "1"}]}, string_contract).code,
            "OUTPUT_VALID",
        )
        self.assertEqual(
            validate_collection_output({"items": [{"id": 1}]}, string_contract).code,
            "TAIL_MISMATCH",
        )

    def test_tail_marker_contract_rejects_unsupported_expected_types(self):
        for expected in (True, 1.0, [], {}):
            with self.subTest(expected_type=type(expected).__name__):
                with self.assertRaises(ValueError):
                    CollectionContract(items_key="items", tail_key="id", expected_tail=expected)

    def test_page_exhaustion_stops_before_unpermitted_collection_work(self):
        started_pages = []

        def collect(args, context):
            started_pages.append(context.consume_page())
            context.consume_page()
            self.fail("unpermitted page work must not start")

        result = self.runtime(collect).run(
            [{"name": "collect_items", "arguments": {"marker": "private-page"}}],
            max_pages=1,
            collection_contract=self.contract(),
        )

        self.assertEqual(started_pages, [1])
        self.assertEqual(result["state"], "LIMIT_REACHED")
        self.assertEqual(result["stop_reason"], "PAGE_BUDGET_EXHAUSTED")
        self.assertIsNone(result["collection_result"])
        trace = read_agent_trace(self.store, result["run_id"])
        self.assertEqual(trace["steps"][0]["result_code"], "PAGE_BUDGET_EXHAUSTED")
        self.assertEqual(trace["terminal"]["pages_consumed"], 1)
        self.assertEqual(trace["terminal"]["max_pages"], 1)
        self.assertIsInstance(trace["terminal"]["budget_consumed_ms"], int)
        self.assertNotIn("private-page", json.dumps(trace))

    def test_diagnostic_attempt_bounds_and_agreement_do_not_establish_correctness(self):
        invocations = []

        def collect(args, context):
            invocations.append(args.marker)
            context.consume_page()
            return {
                "items": [
                    {"id": "item-1", "title": "synthetic"},
                    {"id": "item-2", "title": "synthetic"},
                ],
                "count": 2,
            }

        runtime = self.runtime(collect)
        call = [{"name": "collect_items", "arguments": {"marker": "repeat"}}]
        for max_attempts in (2, 3):
            with self.subTest(max_attempts=max_attempts):
                result = runtime.diagnose_slice(
                    call,
                    max_attempts=max_attempts,
                    max_pages=1,
                    collection_contract=self.contract(),
                )
                self.assertEqual(result["attempt_count"], max_attempts)
                self.assertTrue(result["agreement"])
                self.assertEqual(result["correctness"], "NOT_ESTABLISHED")
                self.assertEqual(result["interpretation"], "AGREEMENT_IS_NOT_CORRECTNESS")
                self.assertTrue(all(
                    attempt["stop_reason"] == "SUCCESS_ARTIFACT_VERIFIED"
                    and attempt["pages_consumed"] == 1
                    for attempt in result["attempts"]
                ))

        before = len(invocations)
        for invalid_attempts in (1, 4):
            with self.subTest(invalid_attempts=invalid_attempts):
                with self.assertRaises(ValueError):
                    runtime.diagnose_slice(call, max_attempts=invalid_attempts)
        self.assertEqual(len(invocations), before)

    def test_diagnostic_terminal_escape_outcomes_stop_after_one_attempt(self):
        for outcome in ("AUTH_REQUIRED", "NOT_AVAILABLE", "SOURCE_CHANGED"):
            with self.subTest(outcome=outcome):
                invocations = []

                def stop(args, context, code=outcome):
                    invocations.append(args.marker)
                    raise AgentToolError(code)

                result = self.runtime(stop).diagnose_slice(
                    [{"name": "collect_items", "arguments": {"marker": "private-stop"}}],
                    max_attempts=3,
                    max_pages=1,
                    collection_contract=self.contract(),
                )

                self.assertEqual(invocations, ["private-stop"])
                self.assertEqual(result["attempt_count"], 1)
                self.assertFalse(result["agreement"])
                self.assertEqual(result["correctness"], "NOT_ESTABLISHED")
                attempt = result["attempts"][0]
                self.assertEqual(attempt["state"], outcome)
                self.assertEqual(attempt["stop_reason"], outcome)
                trace = read_agent_trace(self.store, attempt["run_id"])
                self.assertEqual(trace["terminal"]["stop_reason"], outcome)
                self.assertNotIn("private-stop", json.dumps(trace))


if __name__ == "__main__":
    unittest.main()
