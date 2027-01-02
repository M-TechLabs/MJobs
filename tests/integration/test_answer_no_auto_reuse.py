"""MJ-REQ-105: no path auto-reuses saved or generated answers."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.applications.preflight import build_preflight_result
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.answer_approval_fixtures import approvals_for


SAFE_QUESTION = "How did you hear about this job?"
SAFE_ANSWER = "LinkedIn"
FACT_A = {
    "id": "deploy-terraform", "text": "I use Terraform for deployments",
    "kind": "skill", "source": "Synthetic profile", "verified": True,
    "user_approved": True, "confidence": 95,
}
FACT_B = {
    "id": "deploy-ansible", "text": "I use Ansible for configuration.",
    "kind": "skill", "source": "Synthetic profile", "verified": True,
    "user_approved": True, "confidence": 92,
}
GENERATED_TEXT = "I use Terraform for deployments. I use Ansible for configuration."


class NoAnswerAutoReuseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(
            PROFILE,
            facts=[*PROFILE["facts"], FACT_A, FACT_B],
            answers=[{
                "id": "heard-answer", "question": SAFE_QUESTION,
                "text": SAFE_ANSWER, "source": "Synthetic review",
                "verified": True, "user_approved": True, "confidence": 95,
            }],
        ))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = self.store.jobs()[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        base = f"/profiles/fixture/applications/{self.application_id}"
        self.match_url = base + "/answers/match"
        self.generate_url = base + "/answers/generate-factual"
        self.export_url = base + "/answers/export"
        self.client = TestClient(
            create_app(self.store, "http://127.0.0.1:1", self.root))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def approve(self, question, text, fact_ids=None):
        body = {"question": question, "text": text}
        if fact_ids:
            body["fact_ids"] = fact_ids
        response = self.client.post("/profiles/fixture/answer-approvals", json=body)
        self.assertEqual(response.status_code, 200, response.text)

    def documents(self):
        return self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents"
        ).json()["documents"]

    def test_matching_api_always_review_required_even_for_approved_safe_question(self):
        self.approve(SAFE_QUESTION, SAFE_ANSWER)
        response = self.client.post(self.match_url, json={"question": SAFE_QUESTION})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["review_gate"]["reason"], "REVIEW_REQUIRED")
        self.assertEqual([row["answer_id"] for row in body["candidates"]],
                         ["heard-answer"])
        self.assertEqual(body["answer_confidence"], {
            "tier": "EXACT_APPROVED", "score": 1.0,
            "reason": "IDENTICAL_QUESTION"})
        self.assertIs(body["candidates"][0]["review_required"], True)

        reused = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": SAFE_QUESTION, "answer_id": "heard-answer",
                "text": SAFE_ANSWER, "reviewed": True,
            }],
        })
        self.assertEqual(reused.status_code, 422, reused.text)
        self.assertIn("Saved and generated answers require review",
                      reused.json()["detail"])

    def test_generated_factual_always_review_required_after_approval(self):
        self.approve("Which tools do you use?", GENERATED_TEXT,
                     ["deploy-terraform", "deploy-ansible"])
        response = self.client.post(self.generate_url, json={
            "question": "Which tools do you use?"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        proposal = body["generated_answer"]
        self.assertTrue(proposal["generated"])
        self.assertTrue(proposal["review_required"])
        self.assertFalse(proposal["approved"])
        self.assertEqual(proposal["text"], GENERATED_TEXT)
        self.assertEqual(body["answer_confidence"]["tier"], "GENERATED_FACTUAL")
        self.assertEqual(body["answer_confidence"]["score"], 0.85)
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["review_gate"]["reason"], "REVIEW_REQUIRED")

        reused = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": "Which tools do you use?", "text": GENERATED_TEXT,
                "generated_fact_ids": ["deploy-terraform", "deploy-ansible"],
                "reviewed": True,
            }],
        })
        self.assertEqual(reused.status_code, 422, reused.text)
        self.assertIn("Saved and generated answers require review",
                      reused.json()["detail"])

    def test_export_only_accepts_manually_reviewed_text_without_reuse_ids(self):
        self.approve(SAFE_QUESTION, SAFE_ANSWER)
        before = len(self.documents())
        for body in (
            {"question": SAFE_QUESTION, "answer_id": "heard-answer",
             "text": SAFE_ANSWER, "reviewed": True},
            {"question": "Which tools do you use?", "text": GENERATED_TEXT,
             "generated_fact_ids": ["deploy-terraform", "deploy-ansible"],
             "reviewed": True},
        ):
            with self.subTest(body=body):
                rejected = self.client.post(self.export_url, json={
                    "profile_id": "fixture", "items": [body]})
                self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(len(self.documents()), before)

        manual = self.client.post(self.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": SAFE_QUESTION, "text": SAFE_ANSWER, "reviewed": True,
            }],
        })
        self.assertEqual(manual.status_code, 201, manual.text)
        document_id = manual.json()["document_id"]
        row = next(item for item in self.documents() if item["id"] == document_id)
        exported = row["generation_context"]["items"][0]
        self.assertEqual(exported["answer_mode"], "USER_ENTERED")
        self.assertIsNone(exported["answer_id"])
        self.assertIsNone(exported["saved_question"])
        self.assertIsNone(exported["match_method"])
        self.assertEqual(exported["confidence_tier"], "UNKNOWN")
        self.assertEqual(exported["confidence_reason"], "NO_SAVED_ANSWER_EVIDENCE")

    def test_preflight_assesses_questionless_legacy_and_allowlisted_answers(self):
        route = {"provider": "mock-ats", "tenant": "example", "requisition": "T"}
        questionnaire = {
            "provider": "mock-ats", "tenant": "example", "requisition": "T",
            "revision": 1,
            "questions": [{
                "id": "heard", "label": SAFE_QUESTION, "required": True,
                "requirements": {"answer_ids": ["heard"]},
            }],
        }
        legacy = {
            "version": 1,
            "answers": [{
                "id": "heard", "text": SAFE_ANSWER, "source": "Legacy slot",
                "verified": True, "user_approved": True, "confidence": 100,
            }],
        }
        result = build_preflight_result(
            legacy, route, questionnaire, {"resume"},
            answer_approvals=approvals_for(legacy["answers"], SAFE_QUESTION),
        )
        self.assertEqual(result["result"], "UNKNOWN")
        self.assertEqual(result["reason"], "ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertEqual(result["answer_review"][0]["question_id"], "heard")
        self.assertIs(result["answer_review"][0]["review_required"], True)
        self.assertEqual(result["answer_review"][0]["reason"], "UNKNOWN_ANSWER")
        self.assertNotIn(SAFE_ANSWER, str(result))

        question_bearing = {"version": 1, "answers": [{
            "id": "heard", "question": SAFE_QUESTION, "text": SAFE_ANSWER,
            "source": "Synthetic review", "verified": True,
            "user_approved": True, "confidence": 100,
        }]}
        reviewed = build_preflight_result(
            question_bearing, route, questionnaire, {"resume"},
            answer_approvals=approvals_for(question_bearing["answers"], SAFE_QUESTION),
        )
        self.assertEqual(reviewed["result"], "UNKNOWN")
        self.assertEqual(reviewed["reason"], "ANSWER_REVIEW_REVIEW_REQUIRED")
        self.assertEqual(reviewed["answer_review"][0]["reason"], "REVIEW_REQUIRED")
        self.assertIs(reviewed["answer_review"][0]["review_required"], True)
        self.assertNotIn(SAFE_ANSWER, str(reviewed))

        optional = {
            **questionnaire,
            "questions": [{**questionnaire["questions"][0], "required": False}],
        }
        optional_result = build_preflight_result(
            question_bearing, route, optional, {"resume"},
            answer_approvals=approvals_for(question_bearing["answers"], SAFE_QUESTION),
        )
        self.assertEqual(optional_result["result"], "PASS")
        self.assertEqual(optional_result["mappings"][0]["answer_ids"], [])
        self.assertIs(optional_result["answer_review"][0]["review_required"], True)


if __name__ == "__main__":
    unittest.main()
