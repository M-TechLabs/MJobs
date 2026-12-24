"""MJ-REQ-105: automatic use needs an explicit approval of the exact answer."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store
from services.answers.review import assess_answer_review
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS, bind_mock_answer_slots
from services.data_export import export_profile_json
from services.documents.answer_approvals import (
    active_answer_approvals,
    approve_answer,
    is_answer_approved,
    question_key,
    revoke_answer_approval,
)
from services.profile_restore import build_restore_plan, preview_profile_restore
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
TOOLS = "Which tools do you use for deployments?"
FACT = {"id": "deploy", "text": "I use Terraform for deployments", "kind": "skill",
        "source": "Synthetic profile", "verified": True, "user_approved": True,
        "confidence": 95}


def answer(identifier, question, text):
    return {"id": identifier, "question": question, "text": text,
            "source": "Synthetic review", "verified": True,
            "user_approved": True, "confidence": 100}


class AnswerApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.save(facts=[FACT], answers=[
            answer("ptsd", TOOLS, "I have PTSD."),
            answer("salary", "What is your salary?", "A synthetic amount."),
            answer("age", "Are you 18+?", "Yes"),
        ])
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def save(self, **changes):
        current = next((row for row in self.store.profiles() if row["id"] == "fixture"), None)
        payload = {**(current or PROFILE), **changes}
        if current:
            payload["expected_version"] = current["version"]
        self.store.save_profile(payload)

    def profile(self):
        return self.store.profile("fixture")

    def approvals(self):
        return active_answer_approvals(self.store, self.profile())

    def test_stored_answer_flags_never_count_as_approval(self):
        self.assertEqual(self.approvals(), [])
        for row in self.profile()["answers"]:
            with self.subTest(question=row["question"]):
                review = assess_answer_review(row["question"], self.profile()["answers"],
                                              approvals=self.approvals())
                self.assertTrue(review["review_required"])
                self.assertEqual(review["matches"], [])

    def test_approval_covers_only_that_question_and_exact_text(self):
        approve_answer(self.store, "fixture", TOOLS, "I have PTSD.")
        approvals = self.approvals()
        self.assertTrue(is_answer_approved(approvals, TOOLS, "I have PTSD."))
        self.assertTrue(is_answer_approved(
            approvals, "  which tools do you use for deployments ", "I have PTSD."))
        for question, text in (
            (TOOLS, "I have PTSD"),
            ("Which tools do you use?", "I have PTSD."),
            ("What is your salary?", "I have PTSD."),
        ):
            with self.subTest(question=question, text=text):
                self.assertFalse(is_answer_approved(approvals, question, text))

    def test_new_approval_replaces_the_previous_text(self):
        approve_answer(self.store, "fixture", TOOLS, "I have PTSD.")
        approve_answer(self.store, "fixture", TOOLS, "I use Terraform.")
        self.assertEqual([row["text"] for row in self.approvals()], ["I use Terraform."])

    def test_approval_belongs_to_one_profile(self):
        self.store.save_profile(dict(PROFILE, id="other", name="Other fixture"))
        approve_answer(self.store, "fixture", TOOLS, "I have PTSD.")
        self.assertEqual(
            active_answer_approvals(self.store, self.store.profile("other")), [])

    def test_legal_age_and_attestation_wording_cannot_be_approved_or_reused(self):
        questions = (
            "Are you over 18?",
            "Are you 18+?",
            "Do you certify that the information provided is true and complete?",
            "Do you confirm that the information provided is true and complete?",
        )
        for question in questions:
            with self.subTest(question=question):
                with self.assertRaisesRegex(ValueError, "ANSWER_APPROVAL_SENSITIVE_QUESTION"):
                    approve_answer(self.store, "fixture", question, "Synthetic answer")
                response = self.client.post(
                    "/profiles/fixture/answer-approvals",
                    json={"question": question, "text": "Synthetic answer"},
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["detail"]["code"],
                                 "ANSWER_APPROVAL_SENSITIVE_QUESTION")
                self.assertFalse(is_answer_approved(
                    [{"question_key": question_key(question),
                      "text": "Synthetic answer", "fact_ids": []}],
                    question, "Synthetic answer"))

    def test_editing_a_cited_fact_requires_approval_again(self):
        approve_answer(self.store, "fixture", TOOLS, FACT["text"], ["deploy"])
        self.assertEqual(len(self.approvals()), 1)
        self.save(facts=[{**FACT, "source": "Edited synthetic source"}])
        self.assertEqual(self.approvals(), [])

    def test_generated_approval_needs_text_supported_by_the_cited_facts(self):
        with self.assertRaisesRegex(ValueError, "ANSWER_APPROVAL_EVIDENCE_UNSUPPORTED"):
            approve_answer(self.store, "fixture", TOOLS, "I use Kubernetes", ["deploy"])
        self.assertEqual(self.approvals(), [])

    def test_mock_slot_binds_only_after_approval(self):
        slot, label = next(iter(MOCK_ANSWER_SLOTS.items()))
        rows = [answer(slot, label, "Synthetic slot answer")]
        self.assertEqual(bind_mock_answer_slots(rows), {})
        approve_answer(self.store, "fixture", label, "Synthetic slot answer")
        self.assertIn(slot, bind_mock_answer_slots(rows, self.approvals()))

    def test_api_records_lists_and_revokes_approvals(self):
        url = "/profiles/fixture/answer-approvals"
        created = self.client.post(url, json={"question": TOOLS, "text": "I have PTSD."})
        self.assertEqual(created.status_code, 200, created.text)
        listed = self.client.get(url)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertIn("I have PTSD.", listed.text)
        approval_id = self.approvals()[0]["id"]
        other = self.client.delete(f"/profiles/other/answer-approvals/{approval_id}")
        self.assertEqual(other.status_code, 404, other.text)
        removed = self.client.delete(f"{url}/{approval_id}")
        self.assertLess(removed.status_code, 300, removed.text)
        self.assertEqual(self.approvals(), [])
        self.assertFalse(revoke_answer_approval(self.store, "fixture", approval_id))

    def test_data_export_keeps_approvals_and_restore_never_reinstates_them(self):
        approve_answer(self.store, "fixture", TOOLS, "I have PTSD.")
        exported = export_profile_json(self.store, "fixture", output_dir=self.root)
        plan = build_restore_plan(exported, "restored")
        self.assertEqual([row["answer_text"] for row in json.loads(exported)["answer_approvals"]],
                         ["I have PTSD."])
        self.assertIn("answer_approvals",
                      preview_profile_restore(exported)["omitted_sections"])
        target = Store(f"sqlite:///{(self.root / 'restored.db').as_posix()}")
        try:
            target.migrate()
            target.bind_workspace_mode("PERSONAL")
            apply_profile_restore(target, plan, self.root, "approval-105")
            self.assertEqual(
                active_answer_approvals(target, target.profile("restored")), [])
        finally:
            target.engine.dispose()

    def test_downgrade_refuses_to_discard_recorded_approvals(self):
        url = f"sqlite:///{(self.root / 'migrated.db').as_posix()}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
            command.upgrade(config, "head")
            migrated = Store(url)
            try:
                migrated.save_profile(dict(PROFILE, answers=[]))
                approve_answer(migrated, "fixture", TOOLS, "I have PTSD.")
                with self.assertRaisesRegex(RuntimeError, "recorded answer approvals"):
                    command.downgrade(config, "20261223ak01")
                self.assertEqual(len(active_answer_approvals(
                    migrated, migrated.profile("fixture"))), 1)
            finally:
                migrated.engine.dispose()

if __name__ == "__main__":
    unittest.main()
