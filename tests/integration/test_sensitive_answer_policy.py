"""Connected acceptance for profile-scoped sensitive answer preferences."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.answers.review import is_review_sensitive_question
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class SensitiveAnswerPolicyIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-sensitive-policy-")
        self.root = Path(self.temp.name)
        self.database = self.root / "sensitive.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(PROFILE))
        other = deepcopy(PROFILE)
        other.update(id="other-profile", name="Other Fixture", email="other@example.test")
        self.store.save_profile(other)
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _save_profile(self, profile):
        current = self.client.get(f"/profiles/{profile['id']}")
        self.assertEqual(current.status_code, 200, current.text)
        payload = {
            key: profile[key]
            for key in ("id", "name", "email", "contact", "preferences")
            if key in profile
        }
        payload["facts"] = [
            {key: row[key] for key in
             ("id", "kind", "text", "source", "verified", "user_approved", "confidence")}
            for row in profile.get("facts", [])
        ]
        payload["answers"] = [
            {key: row[key] for key in
             ("id", "question", "text", "source", "verified", "user_approved", "confidence")
             if key in row}
            for row in profile.get("answers", [])
        ]
        payload["expected_version"] = current.json()["version"]
        return self.client.put("/profiles", json=payload)

    def test_omitted_sensitive_policy_defaults_to_review_and_policy_is_profile_scoped_durable(self):
        initial = self.client.get("/profiles/fixture").json()
        policies = initial.get("preferences", {}).get("sensitive_answer_policies", {})
        self.assertEqual(policies, {})
        self.assertEqual(policies.get("RACE_ETHNICITY", {}).get("mode", "ALWAYS_REQUIRE_REVIEW"),
                         "ALWAYS_REQUIRE_REVIEW")

        initial["preferences"]["sensitive_answer_policies"] = {
            "RACE_ETHNICITY": {"mode": "PREFER_NOT_TO_ANSWER"},
            "SEX_GENDER": {
                "mode": "USE_CONFIGURED_RESPONSE",
                "response": "SYNTHETIC_USER_CONFIGURED_RESPONSE_6f96",
            },
        }
        saved = self._save_profile(initial)
        self.assertEqual(saved.status_code, 200, saved.text)
        other = self.client.get("/profiles/other-profile").json()
        self.assertEqual(other.get("preferences", {}).get("sensitive_answer_policies", {}), {})

        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client.close()
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root))
        reloaded = self.client.get("/profiles/fixture").json()
        self.assertEqual(reloaded["preferences"]["sensitive_answer_policies"], {
            "RACE_ETHNICITY": {"mode": "PREFER_NOT_TO_ANSWER", "response": None},
            "SEX_GENDER": {
                "mode": "USE_CONFIGURED_RESPONSE",
                "response": "SYNTHETIC_USER_CONFIGURED_RESPONSE_6f96",
            },
        })

    def test_unrecognized_or_invalid_policy_never_falls_back_to_a_configured_answer(self):
        profile = self.client.get("/profiles/fixture").json()
        invalid = deepcopy(profile)
        invalid["preferences"]["sensitive_answer_policies"] = {
            "SEX_GENDER": {"mode": "USE_CONFIGURED_RESPONSE"},
        }
        response = self._save_profile(invalid)
        self.assertEqual(response.status_code, 422, response.text)
        # Request validation must not reflect custom validator text or submitted values.
        self.assertNotIn("USE_CONFIGURED_RESPONSE requires an explicit response",
                         str(response.json()))
        self.assertTrue(response.json()["detail"])
        self.assertNotIn("SYNTHETIC_USER_CONFIGURED_RESPONSE", str(response.json()))

        unknown_category = deepcopy(profile)
        unknown_category["preferences"]["sensitive_answer_policies"] = {
            "UNRECOGNIZED_CATEGORY": {"mode": "USE_CONFIGURED_RESPONSE", "response": "synthetic"},
        }
        response = self._save_profile(unknown_category)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("UNRECOGNIZED_CATEGORY", str(response.json()))
        self.assertTrue(response.json()["detail"])

        unchanged = self.client.get("/profiles/fixture").json()
        self.assertEqual(unchanged.get("preferences", {}).get("sensitive_answer_policies", {}), {})

    def test_configured_demographic_text_stays_out_of_answer_bank_and_requires_review_for_export(self):
        secret = "SYNTHETIC_USER_CONFIGURED_RESPONSE_6f96"
        profile = self.client.get("/profiles/fixture").json()
        profile["preferences"]["sensitive_answer_policies"] = {
            "SEX_GENDER": {"mode": "USE_CONFIGURED_RESPONSE", "response": secret},
        }
        response = self._save_profile(profile)
        self.assertEqual(response.status_code, 200, response.text)

        bank = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/answers")
        self.assertEqual(bank.status_code, 200, bank.text)
        self.assertNotIn(secret, str(bank.json()))

        export_url = (
            f"/profiles/fixture/applications/{self.application_id}/answers/export")
        item = {"question": "What is your gender identity?", "text": secret, "reviewed": False}
        before_documents = self.store.count("documents")
        before_attempts = self.store.count("application_attempts")
        denied = self.client.post(export_url, json={"profile_id": "fixture", "items": [item]})
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertEqual(self.store.count("documents"), before_documents)

        reviewed = self.client.post(export_url, json={
            "profile_id": "fixture",
            "items": [{**item, "reviewed": True}],
        })
        self.assertEqual(reviewed.status_code, 201, reviewed.text)
        self.assertEqual(reviewed.json()["external_submission"], "OFF")
        self.assertEqual(self.store.count("application_attempts"), before_attempts)
        document = self.client.get(
            f"/profiles/fixture/documents/{reviewed.json()['document_id']}/txt")
        self.assertEqual(document.status_code, 200, document.text)
        self.assertIn(secret, document.text)
        bank_after_export = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/answers")
        self.assertNotIn(secret, str(bank_after_export.json()))

    def test_suggestion_uses_only_the_active_profile_explicit_policy_without_side_effects(self):
        profile = self.client.get("/profiles/fixture").json()
        profile["preferences"]["sensitive_answer_policies"] = {
            "RACE_ETHNICITY": {"mode": "PREFER_NOT_TO_ANSWER"},
            "SEX_GENDER": {
                "mode": "USE_CONFIGURED_RESPONSE",
                "response": "SYNTHETIC_USER_CONFIGURED_RESPONSE_6f96",
            },
        }
        saved = self._save_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)

        documents_before = self.store.count("documents")
        attempts_before = self.store.count("application_attempts")
        configured = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/sensitive-answer-suggestion",
            json={"question": "What is your gender identity?"},
        )
        self.assertEqual(configured.status_code, 200, configured.text)
        self.assertEqual(configured.json(), {
            "category": "SEX_GENDER",
            "response": "SYNTHETIC_USER_CONFIGURED_RESPONSE_6f96",
            "mode": "USE_CONFIGURED_RESPONSE",
            "source": "PROFILE_CONFIGURATION",
            "review_required": True,
        })

        prefer_not = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/sensitive-answer-suggestion",
            json={"question": "What is your race/ethnicity?"},
        )
        self.assertEqual(prefer_not.status_code, 200, prefer_not.text)
        self.assertEqual(prefer_not.json(), {
            "category": "RACE_ETHNICITY",
            "response": "Prefer not to answer",
            "mode": "PREFER_NOT_TO_ANSWER",
            "source": "PROFILE_CONFIGURATION",
            "review_required": True,
        })

        race_response = "SYNTHETIC_CONFIGURED_RACE_RESPONSE_5c23"
        profile["preferences"]["sensitive_answer_policies"]["RACE_ETHNICITY"] = {
            "mode": "USE_CONFIGURED_RESPONSE", "response": race_response,
        }
        saved = self._save_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)
        demographic = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/sensitive-answer-suggestion",
            json={"question": "What is your race?"},
        )
        self.assertEqual(demographic.status_code, 200, demographic.text)
        self.assertEqual(demographic.json(), {
            "category": "RACE_ETHNICITY",
            "response": race_response,
            "mode": "USE_CONFIGURED_RESPONSE",
            "source": "PROFILE_CONFIGURATION",
            "review_required": True,
        })

        for question in (
            "How do you debug a race condition?",
            "How do you debug race conditions?",
        ):
            with self.subTest(question=question):
                technical_race = self.client.post(
                    f"/profiles/fixture/applications/{self.application_id}/sensitive-answer-suggestion",
                    json={"question": question},
                )
                self.assertEqual(technical_race.status_code, 200, technical_race.text)
                self.assertEqual(technical_race.json(), {
                    "category": None,
                    "response": "",
                    "mode": "ALWAYS_REQUIRE_REVIEW",
                    "review_required": True,
                })
                self.assertNotIn(race_response, technical_race.text)
                self.assertTrue(is_review_sensitive_question(question))

        unknown = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/sensitive-answer-suggestion",
            json={"question": "How would you describe your background?"},
        )
        self.assertEqual(unknown.status_code, 200, unknown.text)
        self.assertEqual(unknown.json(), {
            "category": None,
            "response": "",
            "mode": "ALWAYS_REQUIRE_REVIEW",
            "review_required": True,
        })

        wrong_profile = self.client.post(
            f"/profiles/other-profile/applications/{self.application_id}/sensitive-answer-suggestion",
            json={"question": "What is your gender identity?"},
        )
        self.assertIn(wrong_profile.status_code, (404, 422), wrong_profile.text)
        self.assertEqual(self.store.count("documents"), documents_before)
        self.assertEqual(self.store.count("application_attempts"), attempts_before)

    def test_compound_question_gets_no_configured_suggestion_and_remains_sensitive(self):
        race_response = "SYNTHETIC_RACE_RESPONSE_31af"
        religion_response = "SYNTHETIC_RELIGION_RESPONSE_72bd"
        profile = self.client.get("/profiles/fixture").json()
        profile["preferences"]["sensitive_answer_policies"] = {
            "RACE_ETHNICITY": {
                "mode": "USE_CONFIGURED_RESPONSE", "response": race_response,
            },
            "RELIGION": {
                "mode": "USE_CONFIGURED_RESPONSE", "response": religion_response,
            },
        }
        saved = self._save_profile(profile)
        self.assertEqual(saved.status_code, 200, saved.text)

        documents_before = self.store.count("documents")
        attempts_before = self.store.count("application_attempts")
        question = "What is your race and religious affiliation?"
        response = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/sensitive-answer-suggestion",
            json={"question": question},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "category": None,
            "response": "",
            "mode": "ALWAYS_REQUIRE_REVIEW",
            "review_required": True,
        })
        self.assertNotIn(race_response, response.text)
        self.assertNotIn(religion_response, response.text)
        self.assertTrue(is_review_sensitive_question(question))
        self.assertEqual(self.store.count("documents"), documents_before)
        self.assertEqual(self.store.count("application_attempts"), attempts_before)


if __name__ == "__main__":
    unittest.main()
