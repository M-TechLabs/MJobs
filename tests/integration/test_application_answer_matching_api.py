"""Connected, profile-scoped API coverage for advisory answer suggestions."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class ApplicationAnswerMatchingApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-answer-match-api-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE, answers=[
            {
                "id": "exact-experience",
                "question": "Country",
                "text": "I have five years of synthetic professional experience.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 95,
            }, {
                "id": "fuzzy-experience",
                "question": "COUNTRY? *",
                "text": "A synthetic answer for a fuzzy wording match.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 94,
            }, {
                "id": "semantic-itsm",
                "question": "Which ITSM tools have you used?",
                "text": "I have used synthetic service management tools.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 93,
            }, {
                "id": "semantic-crm",
                "question": "Which customer relationship management systems have you used?",
                "text": "I have used synthetic customer management systems.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 92,
            }, {
                "id": "unapproved-experience",
                "question": "Country",
                "text": "Synthetic response that has not been approved.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": False,
                "confidence": 100,
            }, {
                "id": "low-confidence-experience",
                "question": "Country",
                "text": "Synthetic response below the reuse confidence threshold.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 79,
            }, {
                "id": "medical-question",
                "question": "Do you have a medical condition?",
                "text": "Synthetic medical answer that cannot be reused.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            }, {
                "id": "work-authorization-question",
                "question": "Are you authorized to work in the US?",
                "text": "Synthetic legal answer that requires individual review.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 100,
            },
        ]))
        self.store.save_profile(dict(
            PROFILE, id="other", name="Other fixture", email="other@example.test", answers=[]))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = self.store.jobs("fixture")[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        from apps.api.application_answer_matching import create_application_answer_matching_router
        self.client.app.include_router(create_application_answer_matching_router(self.store))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _url(self, profile_id="fixture", application_id=None):
        application_id = application_id or self.application_id
        return f"/profiles/{profile_id}/applications/{application_id}/answers/match"

    def _state_digest(self):
        with self.store.engine.connect() as connection:
            rows = {
                table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
                for table in m.metadata.sorted_tables
            }
        files = sorted(
            (path.relative_to(self.root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
            for path in self.root.rglob("*") if path.is_file()
        )
        return rows, files

    def test_retired_marks_never_release_grouped_questions_across_applications(self):
        question = "Tell us more about your approach"
        profile = self.store.profile("fixture")
        profile["answers"].append({
            "id": "grouped-held-answer", "question": question,
            "text": "A synthetic saved response.", "source": "Synthetic fixture",
            "verified": True, "user_approved": True, "confidence": 95,
        })
        self.store.save_profile(profile, expected_version=profile["version"])
        jobs = self.store.jobs("fixture")
        self.assertGreaterEqual(len(jobs), 2, "fixture needs two independent applications")
        second_application = prepare(self.store, jobs[1]["id"], "fixture", self.root)
        application_ids = [self.application_id, second_application]

        for application_id in application_ids:
            held = self.client.post(self._url(application_id=application_id),
                                    json={"question": question})
            self.assertEqual(held.status_code, 200, held.text)
            self.assertEqual(held.json()["review_gate"]["reason"], "UNKNOWN_QUESTION")
            self.assertEqual(held.json()["candidates"], [])

        version = self.store.profile("fixture")["version"]
        refused = self.client.post(
            "/profiles/fixture/answer-question-reviews/ordinary",
            json={"question": question, "expected_profile_version": version})
        self.assertIn(refused.status_code, (404, 405), refused.text)
        self.assertEqual(self.store.profile("fixture")["version"], version)
        # Test readback from an isolated post-review snapshot. No screen request.
        profile = self.store.profile("fixture")
        profile["preferences"]["reviewed_ordinary_questions"] = [question]
        self.store.save_profile(profile)

        for application_id in application_ids:
            with self.subTest(application_id=application_id):
                resumed = self.client.post(self._url(application_id=application_id),
                                           json={"question": question})
                self.assertEqual(resumed.status_code, 200, resumed.text)
                self.assertTrue(resumed.json()["review_gate"]["review_required"])
                self.assertEqual(resumed.json()["candidates"], [])

    def test_reviewer_examples_and_fresh_wording_never_offer_a_saved_answer(self):
        import json
        questions = json.loads((Path(__file__).parents[1] / "fixtures" /
                                "legal_question_sensitivity.json").read_text(encoding="utf-8"))["one_use_questions"]
        profile = self.store.profile("fixture")
        profile["answers"] = [
            {"id": f"held-{i}", "question": question, "text": "Private held value",
             "verified": True, "user_approved": True, "source": "fixture", "confidence": 100}
            for i, question in enumerate(questions)
        ]
        self.store.save_profile(profile)
        for question in questions:
            with self.subTest(question=question):
                response = self.client.post(self._url(), json={"question": question})
                self.assertIn(response.status_code, (200, 422))
                body = response.json()
                gate = body.get("detail", body)["review_gate"]
                self.assertTrue(gate["review_required"])
                self.assertEqual(body.get("candidates", []), [])
                self.assertNotIn("Private held value", response.text)

    def test_exact_candidates_are_ranked_reviewed_and_advisory(self):
        question = "Country"
        aligned_profile = dict(
            PROFILE,
            id="aligned",
            name="Aligned answer fixture",
            email="aligned@example.test",
            answers=[
                {
                    "id": "exact-experience",
                    "question": "Country",
                    "text": "A shared synthetic answer for comparison.",
                    "source": "Synthetic user-authored example",
                    "verified": True,
                    "user_approved": True,
                    "confidence": 95,
                }, {
                    "id": "fuzzy-experience",
                    "question": "COUNTRY? *",
                    "text": "A shared synthetic answer for comparison.",
                    "source": "Synthetic user-authored example",
                    "verified": True,
                    "user_approved": True,
                    "confidence": 94,
                },
            ],
        )
        self.store.save_profile(aligned_profile)
        job = self.store.jobs("fixture")[0]
        aligned_application_id = prepare(
            self.store, job["id"], "aligned", self.root,
        )
        before = self._state_digest()

        response = self.client.post(
            self._url("aligned", aligned_application_id), json={"question": question},
        )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["profile_id"], "aligned")
        self.assertEqual(body["application_id"], aligned_application_id)
        self.assertEqual(body["question"], question)
        self.assertFalse(body["review_gate"]["review_required"])
        self.assertIsNone(body["review_gate"]["reason"])
        candidates = body["candidates"]
        self.assertEqual([item["answer_id"] for item in candidates],
                         ["exact-experience", "fuzzy-experience"])
        self.assertEqual([item["method"] for item in candidates],
                         ["EXACT_NORMALIZATION", "EXACT_NORMALIZATION"])
        self.assertEqual([item["score"] for item in candidates], [1.0, 1.0])
        for candidate in candidates:
            self.assertTrue(candidate["verified"])
            self.assertTrue(candidate["user_approved"])
            self.assertGreaterEqual(candidate["confidence"], 80)
            self.assertTrue(candidate["source"])
            self.assertTrue(candidate["explanation"])
        self.assertNotIn("selected", body)
        self.assertNotIn("approved", body)
        self.assertNotIn("export", body)
        self.assertEqual(self._state_digest(), before)

    def test_public_profile_put_float_confidence_is_read_back_and_matchable(self):
        profile = dict(
            PROFILE,
            id="float-confidence",
            name="Float confidence fixture",
            email="float-confidence@example.test",
            facts=PROFILE["facts"],
            answers=[{
                "id": "float-confidence-answer",
                "question": "Country",
                "text": "A synthetic answer saved through the public profile API.",
                "source": "Synthetic user-authored example",
                "verified": True,
                "user_approved": True,
                "confidence": 100.0,
            }],
        )

        saved = self.client.put("/profiles", json=profile)

        self.assertEqual(saved.status_code, 200, saved.text)
        readback = self.client.get("/profiles/float-confidence")
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertIs(type(readback.json()["answers"][0]["confidence"]), float)
        self.assertEqual(readback.json()["answers"][0]["confidence"], 100.0)
        job = self.store.jobs("fixture")[0]
        application_id = prepare(
            self.store, job["id"], "float-confidence", self.root,
        )

        matched = self.client.post(
            self._url("float-confidence", application_id),
            json={"question": "Country"},
        )

        self.assertEqual(matched.status_code, 200, matched.text)
        body = matched.json()
        self.assertFalse(body["review_gate"]["review_required"])
        self.assertEqual(
            [candidate["answer_id"] for candidate in body["candidates"]],
            ["float-confidence-answer"],
        )
        self.assertIs(type(body["candidates"][0]["confidence"]), float)
        self.assertEqual(body["candidates"][0]["confidence"], 100.0)

    def test_conflicting_answer_values_are_review_gated_and_not_returned(self):
        before = self._state_digest()

        response = self.client.post(self._url(), json={
            "question": "Country",
        })

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["review_gate"]["reason"], "CONFLICTING_ANSWERS")
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["candidates"], [])
        self.assertNotIn("five years of synthetic", response.text)
        self.assertNotIn("fuzzy wording match", response.text)
        self.assertEqual(self._state_digest(), before)

    def test_curated_semantic_match_stays_held(self):
        response = self.client.post(self._url(), json={
            "question": "Which IT service management tools have you used?",
        })

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["candidates"], [])
        self.assertTrue(body["review_gate"]["review_required"])

    def test_crm_semantic_match_is_advisory_and_does_not_change_application_state(self):
        before = self._state_digest()

        response = self.client.post(self._url(), json={
            "question": "What CRM systems have you used?",
        })

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["candidates"], [])
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertNotIn("selected", body)
        self.assertNotIn("approved", body)
        self.assertNotIn("export", body)
        self.assertEqual(self._state_digest(), before)

    def test_cross_profile_application_and_missing_profile_fail_closed(self):
        before = self._state_digest()
        cross_profile = self.client.post(self._url("other"), json={
            "question": "Country",
        })
        self.assertEqual(cross_profile.status_code, 404, cross_profile.text)
        self.assertNotIn("exact-experience", cross_profile.text)

        missing_profile = self.client.post(self._url("missing-profile"), json={
            "question": "Country",
        })
        self.assertEqual(missing_profile.status_code, 404, missing_profile.text)
        self.assertEqual(self._state_digest(), before)

    def test_legal_holds_block_exact_saved_candidates(self):
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "legal_question_sensitivity.json"
        questions = json.loads(fixture.read_text(encoding="utf-8"))["hard_hold_questions"]
        profile = self.store.profile("fixture")
        profile["answers"] = [
            {"id": f"held-{index}", "question": question, "text": "Synthetic response",
             "source": "Synthetic fixture", "verified": True, "user_approved": True,
             "confidence": 100}
            for index, question in enumerate(questions)
        ]
        self.store.save_profile(profile, expected_version=profile["version"])
        for question in questions:
            with self.subTest(question=question):
                response = self.client.post(self._url(), json={"question": question})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json(), {"detail": {
                    "code": "ANSWER_MATCH_SENSITIVE_QUESTION",
                    "review_gate": {"review_required": True, "reason": "SENSITIVE_QUESTION"},
                }})

    def test_unsupported_invalid_and_sensitive_questions_never_suggest(self):
        unsupported = self.client.post(self._url(), json={
            "question": "Describe your favorite fictional dessert.",
        })
        self.assertEqual(unsupported.status_code, 200, unsupported.text)
        self.assertEqual(unsupported.json()["candidates"], [])

        saved_sensitive_near_match = self.client.post(self._url(), json={
            "question": "Do you have a condition?",
        })
        self.assertEqual(saved_sensitive_near_match.status_code, 200,
                         saved_sensitive_near_match.text)
        self.assertEqual(saved_sensitive_near_match.json()["candidates"], [])

        before = self._state_digest()
        for body in ({}, {"question": ""}, {"question": "   "}):
            with self.subTest(body=body):
                invalid = self.client.post(self._url(), json=body)
                self.assertEqual(invalid.status_code, 422, invalid.text)

        for legal_question in (
            "Are you authorized to work in the US?",
            "Are you legally authorized for employment in the United States?",
        ):
            with self.subTest(question=legal_question):
                legal_review = self.client.post(self._url(), json={"question": legal_question})
                self.assertEqual(legal_review.status_code, 200, legal_review.text)
                legal_body = legal_review.json()
                self.assertEqual(legal_body["review_gate"]["reason"], "SENSITIVE_QUESTION")
                self.assertTrue(legal_body["review_gate"]["review_required"])
                self.assertEqual(len(legal_body["review_gate"]["fingerprint"]), 64)
                self.assertEqual(legal_body["candidates"], [])
                self.assertNotIn("medical-question", legal_review.text)
                self.assertNotIn("work-authorization-question", legal_review.text)
                self.assertNotIn("Synthetic legal answer", legal_review.text)

        for question in (
            "Do you have a medical condition?",
            "What is your ethnicity?",
        ):
            with self.subTest(question=question):
                sensitive = self.client.post(self._url(), json={"question": question})
                self.assertEqual(sensitive.status_code, 422, sensitive.text)
                self.assertNotIn("medical-question", sensitive.text)
        self.assertEqual(self._state_digest(), before)


if __name__ == "__main__":
    unittest.main()
