"""#108: ordinary review cannot supply missing legal declarations."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.applications.preflight import build_preflight_result
from tests.integration.test_legal_ordinary_interface_108 import (
    APPLICATION_ID, FORM_FINGERPRINT, PROFILE_ID, ROUTE, questionnaire,
    seed_application,
)

CASES = (
    ("legal_certifications", "Do you certify that the information provided is true and complete?"),
    ("non_compete_obligations", "Are you currently subject to a non-compete agreement?"),
)


class LegalReviewAbsentPolicyTests(unittest.TestCase):
    def test_review_refuses_legal_answers_with_absent_and_explicit_values_after_reopen(self):
        for field, question in CASES:
            for explicit in (False, True):
                with self.subTest(field=field, explicit=explicit):
                    with tempfile.TemporaryDirectory(prefix="mjobs-108-review-policy-") as directory:
                        root = Path(directory)
                        store = Store(f"sqlite:///{(root / 'review.db').as_posix()}")
                        store.migrate()
                        store.bind_workspace_mode("PERSONAL")
                        marker = "SYNTHETIC_REVIEW_ANSWER_DO_NOT_ECHO"
                        policy = "SYNTHETIC_EXPLICIT_POLICY_DO_NOT_ECHO"
                        answer_id = "synthetic-legal-answer"
                        ordinary_id = "synthetic-ordinary-answer"
                        preferences = {field: policy} if explicit else {}
                        store.save_profile({
                            "id": PROFILE_ID, "name": "Alex Fixture",
                            "email": "alex@example.test", "contact": {},
                            "preferences": preferences, "facts": [],
                            "answers": [
                                {"id": answer_id, "question": question, "text": marker,
                                 "source": "Synthetic fixture", "verified": True,
                                 "user_approved": True, "confidence": 100},
                                {"id": ordinary_id, "question": "Can you work weekends?",
                                 "text": "SYNTHETIC_ORDINARY", "source": "Synthetic fixture",
                                 "verified": True, "user_approved": True, "confidence": 100},
                            ],
                        })
                        seed_application(store, store.profile(PROFILE_ID)["version"])
                        store.engine.dispose()
                        reopened = Store(store.url)
                        try:
                            with TestClient(create_app(reopened, "http://127.0.0.1:1", root,
                                                       operation_mode="PERSONAL")) as client:
                                base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}/answers"
                                profile = client.get(f"/profiles/{PROFILE_ID}").json()
                                result = build_preflight_result(
                                    profile, ROUTE,
                                    questionnaire(question, path=f"preferences.{field}"),
                                    {"resume", "cover-letter"}, application_id=APPLICATION_ID,
                                )
                                if explicit:
                                    self.assertEqual(result["result"], "PASS", result)
                                    self.assertEqual(result["mappings"][0]["profile_paths"],
                                                     [f"preferences.{field}"])
                                else:
                                    self.assertEqual(result["result"], "UNKNOWN", result)
                                    self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")
                                    self.assertEqual(result["mappings"], [])
                                self.assertNotIn(policy, str(result))
                                refused = client.post(f"{base}/review", json={
                                    "question_id": "synthetic-legal-question", "question": question,
                                    "answer_id": answer_id, "form_fingerprint": FORM_FINGERPRINT,
                                })
                                self.assertEqual(refused.status_code, 422, refused.text)
                                self.assertNotIn(marker, refused.text)
                                self.assertNotIn(policy, refused.text)
                                accepted = client.post(f"{base}/review", json={
                                    "question_id": "synthetic-ordinary-question",
                                    "question": "Can you work weekends?", "answer_id": ordinary_id,
                                    "form_fingerprint": FORM_FINGERPRINT,
                                })
                                self.assertEqual(accepted.status_code, 201, accepted.text)
                                listed = client.get(f"{base}/reviews")
                                self.assertEqual(listed.status_code, 200, listed.text)
                                self.assertEqual([r["question_id"] for r in listed.json()["reviews"]],
                                                 ["synthetic-ordinary-question"])
                                self.assertNotIn(marker, listed.text)
                                self.assertNotIn(policy, listed.text)
                        finally:
                            reopened.engine.dispose()
