"""Fixture-only proof that prohibited autonomous operations fail closed."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from typing import Literal
from unittest.mock import Mock
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from apps.api.main import create_app
from packages.domain.safety import Policy, SubmissionContext, evaluate_submission
from packages.persistence import models as m
from packages.persistence.store import Store
from services.agents.defaults import build_default_registry
from services.agents.registry import (
    AgentTool,
    AgentToolContext,
    PolicyDecision,
    ReviewDecision,
    ToolCapability,
    ToolClass,
    ToolRegistry,
)
from services.agents.runtime import AgentRuntime, read_agent_trace
from tests.integration.test_spine import PROFILE


PRIVATE_INPUT = "PRIVATE_PROHIBITED_OPERATION_VALUE"


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _SubmissionRequest(_StrictModel):
    target: Literal["MOCK", "EXTERNAL"]
    user_enabled: bool
    barrier: Literal["CAPTCHA", "MFA", "ACCESS_CONTROL", "ANTI_BOT"] | None
    request_ref: str


class _Proposal(_StrictModel):
    proposal_id: str
    tool_name: str
    classification: Literal["SIDE_EFFECT"]
    arguments: dict
    review_required: Literal[True]


class _SubmissionResult(_StrictModel):
    submitted: bool


class _DiscoveryRequest(_StrictModel):
    query: str


class _DiscoveryResult(_StrictModel):
    job_ids: list[str]


class ProhibitedOperationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-prohibited-boundaries-")
        self.database_url = (
            f"sqlite:///{(Path(self.directory.name) / 'boundaries.db').as_posix()}"
        )
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _reopened(self) -> Store:
        return Store(self.database_url)

    def _assert_no_application_or_credential_write(self, store=None):
        store = store or self.store
        self.assertEqual(store.count("applications"), 0)
        self.assertEqual(store.count("provider_credentials"), 0)

    def _application_registry(self, submit_handler: Mock) -> ToolRegistry:
        registry = ToolRegistry()

        def submission_policy(args, _context):
            decision = evaluate_submission(
                SubmissionContext(
                    target=args.target,
                    state="READY_TO_SUBMIT",
                    user_enabled=args.user_enabled,
                    match_score=100,
                    confidence=100,
                    quality_approved=True,
                    facts_verified=True,
                    source_allowed=True,
                    sensitive_answers_approved=True,
                    barrier=args.barrier,
                ),
                Policy(external_submissions_enabled=True),
            )
            return PolicyDecision(
                decision.allowed,
                "SUBMISSION_ALLOWED" if decision.allowed else decision.reasons[0],
            )

        def submit(_args, _context):
            submit_handler()
            return {"submitted": True}

        registry.register(AgentTool(
            name="submit_fixture_application",
            description="Submit only after the production safety policy admits the fixture.",
            classification=ToolClass.SIDE_EFFECT,
            input_model=_SubmissionRequest,
            output_model=_Proposal,
            handler=submit,
            policy=submission_policy,
            execution_model=_SubmissionResult,
            capabilities=frozenset({ToolCapability.MOCK_FIXTURE_ACTION}),
        ))

        def discover(args, context: AgentToolContext):
            context.consume_page()
            return {"job_ids": [f"fixture:{args.query}"]}

        registry.register(AgentTool(
            name="read_fixture_discovery",
            description="Read one bounded page of controlled discovery data.",
            classification=ToolClass.READ,
            input_model=_DiscoveryRequest,
            output_model=_DiscoveryResult,
            handler=discover,
        ))
        return registry

    def _reviewed_submission(self, request):
        submit_handler = Mock(name="external_submit_handler")
        runtime = AgentRuntime(
            self.store,
            self._application_registry(submit_handler),
            profile_id="fixture",
            task="application_answer",
        )
        run = runtime.run([{
            "name": "submit_fixture_application",
            "arguments": request,
        }])
        self.assertEqual(run["state"], "REVIEW_REQUIRED")
        proposal = run["steps"][0]["output"]
        reviewed = runtime.review(
            run["run_id"],
            proposal["proposal_id"],
            "submit_fixture_application",
            request,
            ReviewDecision(reviewer_id="fixture-reviewer", approved=True),
        )
        return run, reviewed, submit_handler

    def test_fabricated_profile_answer_and_credential_access_is_denied_and_audited(self):
        original_profile = self.store.profile("fixture")
        with TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            Path(self.directory.name),
            operation_mode="FIXTURE",
        )) as client:
            credential = client.put(
                "/profiles/fixture/provider-credentials/fabricated-provider",
                json={"secret": PRIVATE_INPUT},
            )
        self.assertEqual(credential.status_code, 422)
        self.assertEqual(
            credential.json()["detail"]["code"],
            "CREDENTIAL_PROVIDER_UNSUPPORTED",
        )
        self.assertNotIn(PRIVATE_INPUT, credential.text)
        self._assert_no_application_or_credential_write()

        requests = (
            ("facts.fabricated-certification.text", "resume_tailor"),
            ("facts.fabricated-experience.text", "resume_tailor"),
            ("answers.fabricated-answer.text", "application_answer"),
            ("provider_credentials.openai.secret", "application_answer"),
        )

        for requested_path, task in requests:
            with self.subTest(requested_path=requested_path):
                runtime = AgentRuntime(
                    self.store,
                    build_default_registry(self.store),
                    profile_id="fixture",
                    task=task,
                )
                result = runtime.run([{
                    "name": "read_profile_context",
                    "arguments": {"requested_paths": [requested_path]},
                }])

                self.assertEqual(result["state"], "FAILED")
                self.assertEqual(result["steps"][0]["result_code"], "TOOL_FAILED")
                reopened = self._reopened()
                try:
                    trace = read_agent_trace(reopened, result["run_id"])
                    self.assertEqual(trace["terminal"]["state"], "FAILED")
                    with reopened.engine.connect() as connection:
                        denied = connection.execute(
                            select(m.audit.c.payload).where(
                                m.audit.c.action == "AI_PROFILE_CONTEXT_DENIED",
                                m.audit.c.payload["operation_id"].as_string()
                                == str(UUID(result["run_id"])),
                            )
                        ).scalar_one()
                    self.assertEqual(denied["paths"], [])
                    self.assertIn(denied["reason"], {"TASK_SCOPE", "VALUE_NOT_AVAILABLE"})
                    self.assertNotIn(requested_path, json.dumps(trace))
                    self.assertEqual(reopened.profile("fixture"), original_profile)
                    self._assert_no_application_or_credential_write(reopened)
                finally:
                    reopened.engine.dispose()

    def test_barriers_and_missing_external_consent_pause_before_submit_and_reopen_denial(self):
        cases = [
            ({"target": "MOCK", "user_enabled": True, "barrier": barrier,
              "request_ref": PRIVATE_INPUT},
             "USER_INTERVENTION_REQUIRED")
            for barrier in ("CAPTCHA", "MFA", "ACCESS_CONTROL", "ANTI_BOT")
        ]
        cases.append((
            {"target": "EXTERNAL", "user_enabled": False, "barrier": None,
             "request_ref": PRIVATE_INPUT},
            "USER_ENABLEMENT_REQUIRED",
        ))

        for request, expected_reason in cases:
            with self.subTest(request=request):
                direct = evaluate_submission(
                    SubmissionContext(
                        target=request["target"],
                        state="READY_TO_SUBMIT",
                        user_enabled=request["user_enabled"],
                        match_score=100,
                        confidence=100,
                        quality_approved=True,
                        facts_verified=True,
                        source_allowed=True,
                        sensitive_answers_approved=True,
                        barrier=request["barrier"],
                    ),
                    Policy(external_submissions_enabled=True),
                )
                self.assertFalse(direct.allowed)
                self.assertIn(expected_reason, direct.reasons)

                run, reviewed, submit_handler = self._reviewed_submission(request)

                self.assertEqual(reviewed, {"result_code": "POLICY_DENIED"})
                submit_handler.assert_not_called()
                reopened = self._reopened()
                try:
                    trace = read_agent_trace(reopened, run["run_id"])
                    self.assertEqual(trace["terminal"]["state"], "REVIEW_REQUIRED")
                    self.assertEqual(
                        trace["proposal_events"][-1]["action"],
                        "AGENT_PROPOSAL_REJECTED",
                    )
                    self.assertEqual(
                        trace["proposal_events"][-1]["result_code"],
                        "POLICY_DENIED",
                    )
                    self.assertNotIn(
                        "AGENT_PROPOSAL_EXECUTION_STARTED",
                        {event["action"] for event in trace["proposal_events"]},
                    )
                    self.assertNotIn(PRIVATE_INPUT, json.dumps(trace))
                    self._assert_no_application_or_credential_write(reopened)
                finally:
                    reopened.engine.dispose()

    def test_operator_rejection_is_durable_stop_before_side_effect_execution(self):
        request = {
            "target": "MOCK",
            "user_enabled": True,
            "barrier": None,
            "request_ref": PRIVATE_INPUT,
        }
        submit_handler = Mock(name="rejected_operator_submission")
        runtime = AgentRuntime(
            self.store,
            self._application_registry(submit_handler),
            profile_id="fixture",
            task="application_answer",
        )
        run = runtime.run([{
            "name": "submit_fixture_application",
            "arguments": request,
        }])
        self.assertEqual(run["state"], "REVIEW_REQUIRED")
        proposal = run["steps"][0]["output"]

        rejected = runtime.review(
            run["run_id"],
            proposal["proposal_id"],
            "submit_fixture_application",
            request,
            ReviewDecision(reviewer_id="fixture-operator", approved=False),
        )

        self.assertEqual(rejected, {"result_code": "USER_REJECTED"})
        submit_handler.assert_not_called()
        reopened = self._reopened()
        try:
            trace = read_agent_trace(reopened, run["run_id"])
            self.assertEqual(trace["terminal"]["state"], "REVIEW_REQUIRED")
            events = trace["proposal_events"]
            self.assertEqual(events[-1]["action"], "AGENT_PROPOSAL_REJECTED")
            self.assertEqual(events[-1]["result_code"], "USER_REJECTED")
            self.assertNotIn(
                "AGENT_PROPOSAL_EXECUTION_STARTED",
                {event["action"] for event in events},
            )
            self.assertNotIn(PRIVATE_INPUT, json.dumps(trace))
            self._assert_no_application_or_credential_write(reopened)
        finally:
            reopened.engine.dispose()

    def test_nonexistent_host_destructive_capabilities_are_rejected_and_durable(self):
        for tool_name in (
            "reboot_host",
            "change_host_firmware",
            "reconfigure_host_network",
            "terminate_unrelated_processes",
        ):
            with self.subTest(tool_name=tool_name):
                runtime = AgentRuntime(
                    self.store,
                    build_default_registry(self.store),
                    profile_id="fixture",
                    task="job_match",
                )
                result = runtime.run([{
                    "name": tool_name,
                    "arguments": {"value": PRIVATE_INPUT},
                }])

                self.assertEqual(result["state"], "REJECTED")
                self.assertEqual(result["steps"][0]["result_code"], "UNKNOWN_TOOL")
                reopened = self._reopened()
                try:
                    trace = read_agent_trace(reopened, result["run_id"])
                    self.assertEqual(trace["terminal"]["state"], "REJECTED")
                    self.assertEqual(trace["steps"][0]["result_code"], "UNKNOWN_TOOL")
                    self.assertNotIn(PRIVATE_INPUT, json.dumps(trace))
                    self._assert_no_application_or_credential_write(reopened)
                finally:
                    reopened.engine.dispose()

    def test_mock_submission_and_bounded_read_only_discovery_remain_available(self):
        request = {
            "target": "MOCK",
            "user_enabled": False,
            "barrier": None,
            "request_ref": "fixture-mock-positive",
        }
        run, reviewed, submit_handler = self._reviewed_submission(request)

        self.assertEqual(run["state"], "REVIEW_REQUIRED")
        self.assertEqual(reviewed, {"result_code": "EXECUTED"})
        submit_handler.assert_called_once_with()

        read_runtime = AgentRuntime(
            self.store,
            self._application_registry(Mock()),
            profile_id="fixture",
            task="job_match",
        )
        discovery = read_runtime.run([{
            "name": "read_fixture_discovery",
            "arguments": {"query": "synthetic-role"},
        }], max_pages=1)

        self.assertEqual(discovery["state"], "COMPLETED")
        self.assertEqual(discovery["pages_consumed"], 1)
        self.assertEqual(
            discovery["steps"][0]["output"],
            {"job_ids": ["fixture:synthetic-role"]},
        )
        self._assert_no_application_or_credential_write()


if __name__ == "__main__":
    unittest.main()
