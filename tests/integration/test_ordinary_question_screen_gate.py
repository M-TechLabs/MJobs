"""Retired classification routes, stored snapshots and import boundaries."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from sqlalchemy import select
from packages.persistence.store import Store
from services.answers.question_sensitivity import classify_question
from services.data_export import export_profile_backup
from tests.integration.test_spine import PROFILE


OWNER_SCREEN_ORDINARY_PROOF = "owner_screen_action:mark-question-ordinary:v1"


class OrdinaryQuestionScreenGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-ordinary-screen-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'ordinary.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def profile_payload(self, **preferences):
        profile = self.store.profile("fixture")
        payload = {
            "id": profile["id"], "name": profile["name"], "email": profile["email"],
            "expected_version": profile["version"],
            "contact": profile.get("contact") or {},
            "preferences": {**(profile.get("preferences") or {}), **preferences},
            "facts": [{
                key: row.get(key) if key != "id" else row.get("fact_id", row.get("id"))
                for key in ("id", "kind", "text", "source", "confidence",
                            "verified", "user_approved")
            } for row in profile["facts"]],
            "answers": profile["answers"],
        }
        return payload

    def test_direct_api_mark_and_profile_put_are_refused_without_screen_context(self):
        version = self.store.profile("fixture")["version"]
        for headers in ({}, {"X-MJobs-Actor": "agent"}, {"X-MJobs-Actor": "worker"},
                        {"X-MJobs-Actor": "automation"}, {"Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=headers):
                response = self.client.post(
                    "/profiles/fixture/answer-question-reviews/ordinary",
                    headers=headers,
                    json={"question": "Tell us more about your approach",
                          "expected_profile_version": version},
                )
                if "Sec-Fetch-Site" in headers:
                    self.assertEqual(response.status_code, 403)
                else:
                    self.assertIn(response.status_code, (404, 405), response.text)
        self.assertFalse(any("answer-question-reviews" in route for route in self.client.app.openapi()["paths"]))

        response = self.client.put("/profiles", json=self.profile_payload(
            reviewed_ordinary_questions=["Tell us more about your approach"],
        ))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("reviewed_ordinary_questions", self.store.profile("fixture")["preferences"])

        new_profile = deepcopy(PROFILE)
        new_profile.update(id="new-owner", preferences={"reviewed_ordinary_questions": ["Country"]})
        self.assertEqual(self.client.put("/profiles", json=new_profile).status_code, 422)
        self.assertEqual(len(self.store.profiles()), 1)
        copied = self.profile_payload(
            reviewed_ordinary_questions=["Country"],
            reviewed_ordinary_question_proofs={"Country": OWNER_SCREEN_ORDINARY_PROOF},
        )
        self.assertEqual(self.client.put("/profiles", json=copied).status_code, 422)
        self.assertEqual(self.store.profile("fixture")["version"], version)

    def seed_historical_marks(self):
        with self.store.engine.begin() as connection:
            contact = connection.scalar(select(m.profile_versions.c.contact))
            contact["preferences"].update({
                "reviewed_ordinary_questions": ["Country", "Old saved wording"],
                "reviewed_ordinary_question_proofs": {"Old saved wording": OWNER_SCREEN_ORDINARY_PROOF},
            })
            connection.execute(m.profile_versions.update().values(contact=contact))

    def test_existing_marks_with_and_without_proof_are_ignored(self):
        self.seed_historical_marks()
        stored = self.store.profile("fixture")
        self.assertEqual(classify_question("Old saved wording", ["Old saved wording"]), "UNKNOWN")
        for profile in (stored, self.client.get("/profiles/fixture").json()):
            self.assertNotIn("reviewed_ordinary_questions", profile["preferences"])
            self.assertNotIn("reviewed_ordinary_question_proofs", profile["preferences"])
            self.assertNotIn("ordinary_question_reviews", profile)

    def test_legal_eligibility_and_attestation_never_markable_even_from_screen(self):
        questions = (
            "Are you legally authorized to work in the United States?",
            "Do you require visa sponsorship?",
            "Are you eligible for this position?",
            "Will you be 18 by your start date?",
            "Do you currently have a valid permit to work in Canada?",
            "Do you currently have any conflicts of interest?",
            "Do you meet the minimum age for this role?",
            "I attest to the above.",
            "What is your visa status?",
            "Did a court ever sentence you for a misdemeanor?",
            "Do you agree to the terms and conditions?",
            "Do you acknowledge all the information?",
            "Do you certify these responses are accurate?",
            "Are you legally permitted to be employed here?",
            "Are you eligible for employment in the United States?",
            "Have you ever been convicted of a felony?",
            "Are you at least 18 years of age?",
            "Do you have a conflict of interest with this employer?",
            "Do you certify that the information provided is true and complete?",
            "Are you currently subject to a non-compete agreement?",
        )
        for question in questions:
            with self.subTest(question=question):
                self.assertEqual(classify_question(question, [question]), "SENSITIVE")
                profile = deepcopy(PROFILE)
                profile["preferences"] = {"reviewed_ordinary_questions": [question]}
                self.store.save_profile(profile)
                self.assertNotIn("reviewed_ordinary_questions", self.store.profile("fixture")["preferences"])

    def test_restore_ignores_marks_with_or_without_proof(self):
        self.seed_historical_marks()
        backup = export_profile_backup(self.store, "fixture")
        self.assertIn("reviewed_ordinary_questions", str(backup))
        preview = self.client.post("/profile-restores/preview", json={"backup": backup})
        self.assertEqual(preview.status_code, 200, preview.text)
        from services.profile_restore import build_restore_plan
        plan = build_restore_plan(backup, "restored")
        self.assertNotIn("reviewed_ordinary_questions", plan["profile"]["preferences"])
        self.assertNotIn("reviewed_ordinary_question_proofs", plan["profile"]["preferences"])
        self.assertEqual(len(self.store.profiles()), 1)

    def test_queue_refuses_embedded_marks_before_admission(self):
        version = self.store.profile("fixture")["version"]
        for field, value in (
            ("reviewed_ordinary_questions", ["Country"]),
            ("reviewed_ordinary_question_proofs", {"Country": OWNER_SCREEN_ORDINARY_PROOF}),
            ("mark_ordinary", True),
        ):
            with self.subTest(field=field):
                response = self.client.post(
                    "/profiles/fixture/applications/synthetic/answer-review-resumes",
                    json={"request_id": "queue-test", "question_id": "country",
                          "question_fingerprint": "a" * 64, "form_fingerprint": "b" * 64,
                          "answer_id": "country", "expected_profile_version": version,
                          field: value})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.store.profile("fixture")["version"], version)

    def test_store_does_not_stamp_unsupplied_proofs(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {
            "reviewed_ordinary_questions": ["Country"],
            "reviewed_ordinary_question_proofs": {
                "Country": OWNER_SCREEN_ORDINARY_PROOF,
            },
        }
        self.store.save_profile(profile)
        stored = self.store.profile("fixture")
        self.assertNotIn("reviewed_ordinary_questions", stored["preferences"])
        self.assertNotIn("reviewed_ordinary_question_proofs", stored["preferences"])


if __name__ == "__main__":
    unittest.main()
