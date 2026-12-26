"""API regressions for cover-letter approval and free-form answer safety."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskRouter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


class _StandInProvider:
    name = "openai"
    capabilities = ProviderCapabilities(
        text_generation=True, structured_output=True,
    )

    def __init__(self, calls):
        self.calls = calls

    def generate(self, *, task: str, model: str | None, prompt: str,
                 timeout_seconds: float, response_schema=None,
                 cancellation_event=None):
        self.calls.append({
            "task": task, "model": model, "prompt": prompt,
            "timeout_seconds": timeout_seconds,
            "response_schema": response_schema,
        })
        if task == "cover_letters":
            return json.dumps({"fact_ids": ["sql"]})
        if task == "free_form_answers":
            return json.dumps({
                "answer": "Synthetic draft grounded in approved facts.",
                "cited_fact_ids": ["sql"],
            })
        raise AssertionError(f"Unexpected task: {task}")


class AITaskConsumerApiRegressionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ai-consumers-api-",
        )
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'consumers.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.store.save_profile(dict(
            PROFILE, id="other", name="Other Profile",
            email="other@example.test", answers=[],
        ))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        verify_job_company(self.store, job)
        self.job_id = job["id"]
        self.application_id = prepare(
            self.store, self.job_id, "fixture", self.root,
        )
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        detail = self.client.get(
            f"/jobs/{self.job_id}", params={"profile_id": "fixture"},
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        self.job_fingerprint = detail.json()["cover_letter_preview_fingerprint"]
        self.profile_version = self.store.profile("fixture")["version"]

    def _router_factory(self, calls):
        provider = _StandInProvider(calls)

        class StandInRouter(AITaskRouter):
            def __init__(self, configuration):
                super().__init__(
                    configuration,
                    provider_factory=lambda _name: provider,
                )
        return StandInRouter

    def test_cover_preview_and_approval_with_identical_ai_selection_succeeds(self):
        calls = []
        self.store.save_ai_task_settings("fixture", {
            "cover_letters": {
                "provider": "openai", "model": "synthetic-cover",
            },
        })
        router_class = self._router_factory(calls)
        body = {
            "expected_profile_version": self.profile_version,
            "expected_job_fingerprint": self.job_fingerprint,
            "style": "professional",
            "length": "normal",
        }
        with patch(
            "apps.api.cover_letter_preview.AITaskRouter", router_class,
        ):
            preview_response = self.client.post(
                f"/profiles/fixture/jobs/{self.job_id}/cover-letter-preview",
                json=body,
            )
            self.assertEqual(preview_response.status_code, 200,
                             preview_response.text)
            preview = preview_response.json()
            self.assertEqual(preview["ai_task"]["status"], "READY")
            self.assertEqual(preview["ai_task"]["selected_fact_ids"], ["sql"])
            self.assertEqual(preview["fact_ids"], ["sql"])
            preview_sha256 = hashlib.sha256(
                preview["preview_text"].encode("utf-8"),
            ).hexdigest()
            application = self.store.application(self.application_id)
            approval = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/"
                "cover-letter-reviews",
                json={
                    **body,
                    "expected_base_document_version":
                        application["document_version"],
                    "preview_sha256": preview_sha256,
                    "request_id": "ai-cover-approval-identical",
                },
            )
            self.assertEqual(approval.status_code, 201, approval.text)
            saved = approval.json()
            self.assertEqual(saved["preview_sha256"], preview_sha256)
            self.assertFalse(saved["replayed"])
            self.assertEqual([call["task"] for call in calls],
                             ["cover_letters", "cover_letters"])
            self.assertEqual({call["model"] for call in calls},
                             {"synthetic-cover"})
            with self.store.engine.connect() as connection:
                row = connection.execute(select(m.documents).where(
                    m.documents.c.id == saved["document_id"],
                )).mappings().one()
            self.assertEqual(row["fact_ids"], ["sql"])
            self.assertEqual(
                row["generation_context"]["fact_ids"], ["sql"])

    def test_sensitive_work_authorization_question_stays_held_for_ai_draft(self):
        self.store.save_ai_task_settings("fixture", {
            "free_form_answers": {
                "provider": "openai", "model": "synthetic-answer",
            },
        })
        profile_before = self.store.profile("fixture")
        documents_before = self.store.count("documents")
        url = (
            f"/profiles/fixture/applications/{self.application_id}"
            "/answers/match"
        )
        with patch(
            "apps.api.application_answer_matching.AITaskRouter",
            side_effect=AssertionError("sensitive question must not route AI"),
        ):
            for question in (
                "Are you authorized to work in the US?",
                "Are you legally authorized for employment in the United States?",
                "Do you have a medical condition?",
            ):
                with self.subTest(question=question):
                    response = self.client.post(
                        url, json={"question": question, "draft_with_ai": True},
                    )
                    self.assertEqual(response.status_code, 422, response.text)
                    body = response.json()
                    self.assertEqual(
                        body["detail"]["code"],
                        "ANSWER_MATCH_SENSITIVE_QUESTION",
                    )
                    self.assertEqual(
                        body["detail"]["review_gate"]["reason"],
                        "SENSITIVE_QUESTION",
                    )
                    self.assertTrue(
                        body["detail"]["review_gate"]["review_required"],
                    )
                    self.assertNotIn("Synthetic draft", response.text)
                    self.assertNotIn("ai_draft", body)

            # Existing non-draft explicit work-authorization matching stays
            # review-held rather than generating or returning a draft.
            held = self.client.post(
                url,
                json={"question": "Are you authorized to work in the US?"},
            )
            self.assertEqual(held.status_code, 200, held.text)
            body = held.json()
            self.assertEqual(body["review_gate"]["reason"], "SENSITIVE_QUESTION")
            self.assertTrue(body["review_gate"]["review_required"])
            self.assertEqual(body["candidates"], [])
            self.assertNotIn("ai_draft", body)
        self.assertEqual(self.store.profile("fixture"), profile_before)
        self.assertEqual(self.store.count("documents"), documents_before)

    def test_ordinary_free_form_ai_draft_still_returns_review_required_proposal(self):
        calls = []
        self.store.save_ai_task_settings("fixture", {
            "free_form_answers": {
                "provider": "openai", "model": "synthetic-answer",
            },
        })
        router_class = self._router_factory(calls)
        profile_before = self.store.profile("fixture")
        url = (
            f"/profiles/fixture/applications/{self.application_id}"
            "/answers/match"
        )
        with patch(
            "apps.api.application_answer_matching.AITaskRouter", router_class,
        ):
            response = self.client.post(url, json={
                "question": "Have you used Python and SQL?",
                "draft_with_ai": True,
            })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["ai_draft_status"], "READY")
        draft = body["ai_draft"]
        self.assertEqual(draft["answer"],
                         "Synthetic draft grounded in approved facts.")
        self.assertEqual(draft["cited_fact_ids"], ["sql"])
        self.assertEqual(draft["task"], "free_form_answers")
        self.assertEqual(draft["model"], "synthetic-answer")
        self.assertIs(draft["review_required"], True)
        self.assertIs(draft["saved"], False)
        self.assertIs(draft["approved"], False)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.profile("fixture"), profile_before)


if __name__ == "__main__":
    unittest.main()
