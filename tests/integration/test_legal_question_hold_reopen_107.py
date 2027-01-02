"""MJ-REQ-107: a held legal question stays held after profile save and reopen."""
from copy import deepcopy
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
from services.applications import mock_adapter
from services.applications.preflight import latest_preflight, questionnaire_fingerprint
from services.discovery.pipeline import MockClient, discover
from services.documents.generate import prepare
from tests.integration.test_legal_question_preflight import questionnaire
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" /
     "legal_question_sensitivity.json").read_text(encoding="utf-8"),
)
LEGAL_QUESTION = _FIXTURE["preflight_classes"]["preferences.work_authorization"][0]
ANSWER_ID = "synthetic-legal-answer"
MARKER = "SYNTHETIC_HELD_LEGAL_ANSWER_DO_NOT_ECHO"
ORDINARY_QUESTION = _FIXTURE["ordinary_questions"][0]
ORDINARY_ANSWER_ID = "synthetic-ordinary-answer"
ORDINARY_QUESTION_ID = "synthetic-ordinary-question"
ORDINARY_MARKER = "SYNTHETIC_ORDINARY_ANSWER_DO_NOT_ECHO"


def metadata_for(answer_id=ANSWER_ID, *, label=LEGAL_QUESTION,
                 question_id="synthetic-legal-held-question"):
    return questionnaire({
        "id": question_id,
        "label": label,
        "required": True,
        "requirements": {"answer_ids": [answer_id]},
    })


class LegalQuestionHoldReopenTests(unittest.TestCase):
    def test_held_legal_question_refusal_survives_profile_save_and_store_reopen(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-legal-hold-reopen-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'held.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(deepcopy(PROFILE))
            metadata = metadata_for()
            original_get = MockClient.get

            def get_with_legal_question(client, url):
                if "/ats/questions/" in url:
                    class Response:
                        status_code = 200

                        @staticmethod
                        def json():
                            return metadata

                    return Response()
                return original_get(client, url)

            with fixture_server() as origin:
                client = TestClient(create_app(
                    store, origin, root, operation_mode="PERSONAL",
                ))
                try:
                    saved_profile = client.get("/profiles/fixture")
                    self.assertEqual(saved_profile.status_code, 200, saved_profile.text)
                    profile = saved_profile.json()
                    answer = {
                        "id": ANSWER_ID,
                        "question": LEGAL_QUESTION,
                        "text": MARKER,
                        "source": "Synthetic user-approved test fixture",
                        "verified": True,
                        "user_approved": True,
                        "confidence": 100,
                    }
                    ordinary_answer = {
                        "id": ORDINARY_ANSWER_ID,
                        "question": ORDINARY_QUESTION,
                        "text": ORDINARY_MARKER,
                        "source": "Synthetic user-approved test fixture",
                        "verified": True,
                        "user_approved": True,
                        "confidence": 100,
                    }
                    payload = {
                        key: profile[key] for key in
                        ("id", "name", "email", "contact", "preferences")
                    }
                    payload["facts"] = [{
                        "id": row.get("fact_id", row["id"]), "kind": row["kind"],
                        "text": row["text"], "source": row["source"],
                        "confidence": row["confidence"], "verified": row["verified"],
                        "user_approved": row["user_approved"],
                    } for row in profile["facts"]]
                    payload["answers"] = [ordinary_answer, answer]
                    payload["expected_version"] = profile["version"]
                    put = client.put("/profiles", json=payload)
                    self.assertEqual(put.status_code, 200, put.text)
                    self.assertEqual(client.get("/profiles/fixture").json()["answers"][-1],
                                     answer)

                    discover(store, origin, "fixture")
                    verify_discovered_jobs(store)
                    job = next(row for row in store.jobs() if row["requisition"] == "B")
                    application_id = prepare(store, job["id"], "fixture", root)

                    with patch.object(MockClient, "get", get_with_legal_question), \
                         patch.object(mock_adapter, "sync_playwright") as browser:
                        application = mock_adapter.apply_mock(
                            store, application_id, origin, root, submit=False)
                    self.assertEqual(application["state"], "REVIEW_REQUIRED")
                    self.assertEqual(store.count("application_attempts"), 0)
                    browser.assert_not_called()
                    stored = latest_preflight(store, application_id)
                    self.assertEqual(stored["result"], "UNKNOWN")
                    self.assertEqual(stored["reason"], "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
                    self.assertNotIn(MARKER, str(stored))
                    self.assertNotIn(MARKER, str(application))
                finally:
                    client.close()
                    store.engine.dispose()

                reopened = Store(f"sqlite:///{(root / 'held.db').as_posix()}")
                try:
                    self.assertEqual(reopened.application(application_id)["state"],
                                     "REVIEW_REQUIRED")
                    self.assertEqual(reopened.count("application_attempts"), 0)
                    persisted = latest_preflight(reopened, application_id)
                    self.assertEqual(persisted["result"], "UNKNOWN")
                    self.assertEqual(persisted["reason"],
                                     "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
                    self.assertNotIn(MARKER, str(persisted))

                    with TestClient(create_app(
                        reopened, origin, root, operation_mode="PERSONAL",
                    )) as reopened_client:
                        saved = reopened_client.get("/profiles/fixture")
                        self.assertEqual(saved.status_code, 200, saved.text)
                        self.assertEqual(saved.json()["answers"][-1], answer)
                        readback = reopened_client.get(
                            f"/profiles/fixture/applications/{application_id}")
                        self.assertEqual(readback.status_code, 200, readback.text)
                        evidence = readback.json()
                        self.assertEqual(evidence["state"], "REVIEW_REQUIRED")
                        self.assertEqual(
                            evidence["question_preflight"]["reason"],
                            "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        )
                        self.assertNotIn(MARKER, str(evidence))
                        ordinary_metadata = metadata_for(
                            ORDINARY_ANSWER_ID, label=ORDINARY_QUESTION,
                            question_id=ORDINARY_QUESTION_ID)
                        review = reopened_client.post(
                            f"/profiles/fixture/applications/{application_id}/answers/review",
                            json={
                                "question_id": ORDINARY_QUESTION_ID,
                                "question": ORDINARY_QUESTION,
                                "answer_id": ORDINARY_ANSWER_ID,
                                "form_fingerprint": questionnaire_fingerprint(
                                    ordinary_metadata),
                            },
                        )
                        self.assertEqual(review.status_code, 201, review.text)
                        application = reopened.application(application_id)
                        with reopened.engine.connect() as connection:
                            route = dict(connection.execute(select(m.routes).where(
                                m.routes.c.id == application["route_id"],
                            )).mappings().one())

                        def get_with_ordinary_question(client, url):
                            if "/ats/questions/" in url:
                                class Response:
                                    status_code = 200

                                    @staticmethod
                                    def json():
                                        return ordinary_metadata

                                return Response()
                            return original_get(client, url)

                        with patch.object(MockClient, "get", get_with_ordinary_question):
                            ordinary_client = MockClient(origin)
                            try:
                                ordinary_result = mock_adapter._preflight(
                                    reopened, application, route, reopened.profile("fixture"),
                                    {"resume", "cover-letter"}, ordinary_client,
                                )
                            finally:
                                ordinary_client.close()
                        self.assertEqual(ordinary_result["result"], "PASS",
                                         ordinary_result)
                        self.assertNotIn(MARKER, str(ordinary_result))
                        self.assertNotIn(ORDINARY_MARKER, str(ordinary_result))
                        history = reopened_client.get(
                            "/profiles/fixture/audit-history?limit=200")
                        history_body = history.json()
                        self.assertEqual(
                            (history.status_code, history_body.get("profile_id"),
                             any(event["type"] == "PROFILE_UPDATED"
                                 for event in history_body.get("events", [])),
                             any(event["type"] == "RESUME_GENERATED"
                                 and event.get("application_id") == application_id
                                 for event in history_body.get("events", [])),
                             ORDINARY_MARKER in history.text,
                             MARKER in history.text),
                            (200, "fixture", True, True, False, False),
                            history.text,
                        )

                    with patch.object(MockClient, "get", get_with_legal_question), \
                         patch.object(mock_adapter, "sync_playwright") as browser:
                        application_after_reopen = mock_adapter.apply_mock(
                            reopened, application_id, origin, root, submit=False)
                    self.assertEqual(application_after_reopen["state"], "REVIEW_REQUIRED")
                    self.assertEqual(reopened.count("application_attempts"), 0)
                    browser.assert_not_called()
                finally:
                    reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
