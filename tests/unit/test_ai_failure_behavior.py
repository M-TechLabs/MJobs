"""Provider-neutral AI failures preserve deterministic matching and safe recovery."""

import copy
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.consumer import AIJobEvaluation
from services.ai.providers import AIProviderError
from services.discovery.matching import recalculate
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class _SyntheticRouter:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def router_type(self):
        owner = self

        class Router:
            def __init__(self, *_args, **_kwargs):
                pass

            def generate_structured(self, **kwargs):
                owner.calls.append(kwargs)
                if isinstance(owner.outcome, Exception):
                    raise owner.outcome
                return owner.outcome

        return Router


class AIFailureBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-ai-failure-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'mjobs.db').as_posix()}"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        # AI Processing defaults OFF (MJ-REQ-152); these tests exercise the provider path.
        ai_enabled = copy.deepcopy(PROFILE)
        ai_enabled["preferences"] = {
            **(ai_enabled.get("preferences") or {}),
            "automation_switches": {
                "discovery_enabled": True, "company_discovery_enabled": True,
                "ai_processing_enabled": True, "document_generation_enabled": True,
                "application_prep_enabled": True, "auto_submit_enabled": False,
            },
        }
        self.store.save_profile(ai_enabled)
        self.client = TestClient(
            create_app(self.store, "http://127.0.0.1:1", self.root, operation_mode="PERSONAL")
        )
        self.addCleanup(self.client.close)
        response = self.client.post(
            "/jobs/manual",
            json={
                "request_id": "ai-failure-synthetic-job",
                "title": "Infrastructure Engineer",
                "company": "Synthetic Company",
                "description": "Python and SQL infrastructure.",
                "reference_url": "https://jobs.example.test/ai-failure",
                "application_url": "https://apply.example.test/ai-failure",
                "source_details": {},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        recalculate(self.store, "fixture")
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.matches)
                .where(m.matches.c.profile_id == "fixture")
                .values(score=91)
            )
        self.store.save_ai_task_settings(
            "fixture", {"job_scoring": {"provider": "ollama", "model": "synthetic"}}
        )

    def _scores(self):
        with self.store.engine.connect() as connection:
            return tuple(
                connection.execute(
                    select(m.matches.c.job_id, m.matches.c.score)
                    .where(m.matches.c.profile_id == "fixture")
                    .order_by(m.matches.c.job_id)
                ).all()
            )

    def _queue(self):
        response = self.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "ai-failure-behavior-intent"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["operation_id"]

    def _run(self, operation_id, router):
        with (
            patch.dict(
                os.environ,
                {"MJOBS_DATABASE_URL": self.database_url, "MJOBS_OPERATION_MODE": "PERSONAL"},
            ),
            patch("services.ai.durable_evaluation.AITaskRouter", router.router_type()),
            patch.object(
                socket,
                "create_connection",
                side_effect=AssertionError("AI failure tests must not use the network"),
            ),
        ):
            return execute_operation(operation_id)

    def _operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(
                connection.execute(
                    select(m.operations).where(m.operations.c.id == operation_id)
                ).mappings().one()
            )

    def test_unavailable_provider_is_sanitized_and_never_automatically_replayed(self):
        before = self._scores()
        operation_id = self._queue()
        router = _SyntheticRouter(AIProviderError("AI_PROVIDER_UNAVAILABLE"))
        result = self._run(operation_id, router)
        operation = self._operation(operation_id)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["error_category"], "AI_ERROR")
        self.assertEqual(result["failure"], {"code": "AI_ERROR", "category": "AI_ERROR"})
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["retry_count"], 0)
        self.assertIsNone(operation["next_attempt_at"])
        self.assertEqual(operation["recovery_metadata"],
                         {"action": "MANUAL_REVIEW", "error_category": "AI_ERROR"})
        self.assertEqual(self._scores(), before)
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])
        self.assertEqual(len(router.calls), 1)
        # Re-delivering the same durable operation cannot issue another
        # potentially billable call after its first uncertain outcome.
        self._run(operation_id, router)
        self.assertEqual(self._operation(operation_id), operation)
        self.assertEqual(len(router.calls), 1)




    def test_timeout_is_sanitized_terminal_and_does_not_change_matching(self):
        before = self._scores()
        operation_id = self._queue()
        router = _SyntheticRouter(AIProviderError("AI_PROVIDER_TIMEOUT"))

        result = self._run(operation_id, router)
        operation = self._operation(operation_id)

        self.assertEqual(result, {
            "operation_id": operation_id,
            "status": "BLOCKED",
            "error_category": "AI_ERROR",
            "failure": {"code": "AI_ERROR", "category": "AI_ERROR"},
        })
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["recovery_metadata"], {"action": "MANUAL_REVIEW", "error_category": "AI_ERROR"})
        self.assertIsNone(operation["next_attempt_at"])
        self.assertEqual(self._scores(), before)
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])
        self.assertEqual(len(router.calls), 1)

    def test_disabled_provider_is_terminal_before_admission_without_provider_or_network_call(self):
        self.store.save_ai_task_settings(
            "fixture", {"job_scoring": {"provider": "disabled", "model": None}}
        )
        before = self._scores()
        router = _SyntheticRouter(AssertionError("disabled AI must not call a provider"))

        with (
            patch("services.ai.durable_evaluation.AITaskRouter", router.router_type()),
            patch.object(
                socket,
                "create_connection",
                side_effect=AssertionError("disabled AI must not use the network"),
            ),
        ):
            response = self.client.post(
                "/profiles/fixture/ai-cost-plan/evaluate/queued",
                json={"request_id": "ai-disabled-behavior-intent"},
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], {"code": "AI_PROVIDER_DISABLED"})
        with self.store.engine.connect() as connection:
            self.assertEqual(
                connection.execute(
                    select(m.operations.c.id).where(m.operations.c.kind == "AI_EVALUATE_QUEUED")
                ).all(),
                [],
            )
        self.assertEqual(router.calls, [])
        self.assertEqual(self._scores(), before)

    def test_synthetic_success_is_advisory_only_and_preserves_deterministic_score(self):
        before = self._scores()
        operation_id = self._queue()
        router = _SyntheticRouter(
            AIJobEvaluation(category="STRONG", rationale="Synthetic advisory only.")
        )

        result = self._run(operation_id, router)
        readback = self.client.get(
            f"/profiles/fixture/ai-cost-plan/operations/{operation_id}"
        ).json()["result"]

        self.assertEqual(result["status"], "COMPLETED")
        self.assertTrue(readback["deterministic_matches_unchanged"])
        self.assertIsInstance(readback["evaluations"][0]["deterministic_score"], int)
        self.assertGreaterEqual(readback["evaluations"][0]["deterministic_score"], 0)
        self.assertLessEqual(readback["evaluations"][0]["deterministic_score"], 100)
        self.assertEqual(readback["evaluations"][0]["category"], "STRONG")
        self.assertEqual(readback["documents_created"], 0)
        self.assertEqual(readback["document_candidate_ids"], [])
        self.assertEqual(self._scores(), before)
        self.assertEqual(self.store.count("documents"), 0)
        self.assertEqual(len(router.calls), 1)


if __name__ == "__main__":
    unittest.main()
