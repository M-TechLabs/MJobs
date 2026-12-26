"""Owner-screen provenance for exact ordinary question wording."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.domain.profile import OWNER_SCREEN_ORDINARY_PROOF
from packages.persistence.store import Store
from services.answers.question_sensitivity import (
    can_mark_question_ordinary_from_screen,
    classify_question,
    provenanced_reviewed_ordinary_questions,
    unprovenanced_reviewed_ordinary_questions,
)
from services.data_export import export_profile_backup
from tests.integration.test_spine import PROFILE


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
                self.assertEqual(response.status_code, 403, response.text)
                detail = response.json()["detail"]
                if isinstance(detail, dict):
                    self.assertEqual(detail["code"], "OWNER_SCREEN_ACTION_REQUIRED")

        response = self.client.put("/profiles", json=self.profile_payload(
            reviewed_ordinary_questions=["Tell us more about your approach"],
        ))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()["detail"]["code"], "OWNER_SCREEN_ACTION_REQUIRED")
        stored = self.store.profile("fixture")
        self.assertEqual(provenanced_reviewed_ordinary_questions(stored), [])
        self.assertEqual(
            stored["preferences"].get("reviewed_ordinary_questions", []), [])

        new_profile = deepcopy(PROFILE)
        new_profile.update(id="new-owner", preferences={"reviewed_ordinary_questions": ["Country"]})
        self.assertEqual(self.client.put("/profiles", json=new_profile).status_code, 403)
        self.assertEqual(len(self.store.profiles()), 1)
        copied = self.profile_payload(
            reviewed_ordinary_questions=["Country"],
            reviewed_ordinary_question_proofs={"Country": OWNER_SCREEN_ORDINARY_PROOF},
        )
        self.assertEqual(self.client.put("/profiles", json=copied).status_code, 403)
        self.assertEqual(self.store.profile("fixture")["version"], version)

    def test_legacy_unprovenanced_is_ignored_and_listed(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {
            "reviewed_ordinary_questions": ["Country", "Old saved wording"],
        }
        self.store.save_profile(profile)
        stored = self.store.profile("fixture")
        self.assertEqual(provenanced_reviewed_ordinary_questions(stored), [])
        self.assertEqual(
            classify_question(
                "Country", provenanced_reviewed_ordinary_questions(stored)),
            "SENSITIVE",
        )
        readback = self.client.get("/profiles/fixture")
        self.assertEqual(readback.status_code, 200, readback.text)
        body = readback.json()
        self.assertNotIn(
            "reviewed_ordinary_questions", body["preferences"])
        self.assertEqual(
            body["ordinary_question_reviews"]["ignored_reviewed_ordinary_questions"],
            ["Country", "Old saved wording"],
        )

        self.assertNotIn("ordinary_question_reviews",
                         self.client.get("/profiles").json()["profiles"][0])
        # An existing post-review snapshot is test data, never a screen request.
        self.store.save_profile(profile, owner_screen_ordinary_questions=["Country"])
        stored = self.store.profile("fixture")
        self.assertEqual(provenanced_reviewed_ordinary_questions(stored), ["Country"])
        self.assertEqual(
            unprovenanced_reviewed_ordinary_questions(stored), ["Old saved wording"])
        self.assertEqual(
            stored["preferences"]["reviewed_ordinary_question_proofs"],
            {"Country": OWNER_SCREEN_ORDINARY_PROOF},
        )
        self.assertEqual(
            classify_question(
                "Country", provenanced_reviewed_ordinary_questions(stored)),
            "REVIEWED_ORDINARY",
        )

        # A normal profile editor round trip returns only provenanced marks and
        # must not need a screen action or erase legacy ignored data.
        readback = self.client.get("/profiles/fixture").json()
        payload = self.profile_payload()
        payload["preferences"] = readback["preferences"]
        saved = self.client.put("/profiles", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        stored = self.store.profile("fixture")
        self.assertEqual(provenanced_reviewed_ordinary_questions(stored), ["Country"])
        self.assertEqual(
            unprovenanced_reviewed_ordinary_questions(stored), ["Old saved wording"])
        self.assertEqual(
            stored["preferences"]["reviewed_ordinary_question_proofs"],
            {"Country": OWNER_SCREEN_ORDINARY_PROOF},
        )

        for desired in ([], ["Other"], ["Country", "Old saved wording"]):
            payload["preferences"]["reviewed_ordinary_questions"] = desired
            payload["expected_version"] = stored["version"]
            self.assertEqual(self.client.put("/profiles", json=payload).status_code, 403)
            self.assertEqual(self.store.profile("fixture")["version"], stored["version"])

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
                self.assertFalse(can_mark_question_ordinary_from_screen(question))
                self.assertEqual(classify_question(question, [question]), "SENSITIVE")
                profile = deepcopy(PROFILE)
                profile["preferences"] = {"reviewed_ordinary_questions": [question]}
                self.store.save_profile(profile, owner_screen_ordinary_questions=[question])
                stored = self.store.profile("fixture")
                self.assertEqual(provenanced_reviewed_ordinary_questions(stored), [])
                self.assertEqual(unprovenanced_reviewed_ordinary_questions(stored), [question])

    def test_restore_requires_screen_action_and_never_activates_imported_marks(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {
            "reviewed_ordinary_questions": [
                "Country", "Are you legally authorized to work?",
            ],
        }
        self.store.save_profile(profile, owner_screen_ordinary_questions=["Country"])
        self.assertEqual(provenanced_reviewed_ordinary_questions(
            self.store.profile("fixture")), ["Country"])
        backup = export_profile_backup(self.store, "fixture")
        preview = self.client.post("/profile-restores/preview", json={"backup": backup})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(
            "ORDINARY_QUESTION_MARKS_REQUIRE_SCREEN_REVIEW",
            preview.json()["warnings"],
        )
        request = {
            "backup": backup,
            "request_id": "restore-ordinary-screen-check",
            "expected_fingerprint": preview.json()["fingerprint"],
            "confirmed": True,
        }
        refused = self.client.post("/profile-restores", json=request)
        self.assertEqual(refused.status_code, 403, refused.text)
        self.assertEqual(
            refused.json()["detail"]["code"], "OWNER_SCREEN_ACTION_REQUIRED")

        from services.profile_restore import build_restore_plan
        plan = build_restore_plan(backup, "restored")
        self.assertEqual(provenanced_reviewed_ordinary_questions(plan["profile"]), [])
        self.assertEqual(unprovenanced_reviewed_ordinary_questions(plan["profile"]),
                         ["Country", "Are you legally authorized to work?"])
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
        self.assertEqual(provenanced_reviewed_ordinary_questions(stored), [])
        self.assertEqual(
            unprovenanced_reviewed_ordinary_questions(stored), ["Country"])


if __name__ == "__main__":
    unittest.main()
