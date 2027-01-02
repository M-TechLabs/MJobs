"""Synthetic PII regression for reviewed application-answer export audit history."""
import json
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
import tests.integration.test_application_answer_export as answer_export_fixture
from tests.answer_approval_fixtures import review_saved_answer
from tests.integration.test_spine import PROFILE


class TestApplicationAnswerAuditPrivacy(unittest.TestCase):
    def setUp(self):
        self.fixture = answer_export_fixture.ApplicationAnswerExportTests(
            "test_export_requires_explicit_review_and_exact_approved_answer"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_export_audit_is_value_free_after_reopen_and_access_remains_profile_scoped(self):
        fixture = self.fixture
        private_question = "SYNTHETIC_PRIVATE_QUESTION_MARKER"
        private_answer = "SYNTHETIC_PRIVATE_ANSWER_MARKER"
        private_source = "SYNTHETIC_PRIVATE_SOURCE_MARKER"
        profile = dict(PROFILE, answers=[{
            "id": "synthetic-private-answer",
            "question": private_question,
            "text": private_answer,
            "source": private_source,
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }])
        self.assertEqual(fixture.put_profile(profile).status_code, 200)
        review_saved_answer(fixture.store, "fixture", fixture.application_id,
                            private_question, "synthetic-private-answer")
        other_profile = dict(PROFILE, id="other", name="Other fixture",
                             email="other@example.test")
        self.assertEqual(fixture.client.put("/profiles", json=other_profile).status_code, 200)

        response = fixture.client.post(fixture.export_url, json={
            "profile_id": "fixture",
            "items": [{
                "question": private_question,
                "answer_id": "synthetic-private-answer",
                "text": private_answer,
                "reviewed": True,
            }],
        })
        self.assertEqual(response.status_code, 201, response.text)
        document_id = response.json()["document_id"]

        database_url = f"sqlite:///{(fixture.root / 'test.db').as_posix()}"
        fixture.client.close()
        fixture.store.engine.dispose()
        fixture.store = Store(database_url)
        fixture.client = TestClient(create_app(
            fixture.store, "http://127.0.0.1:1", fixture.root
        ))

        owner_export = fixture.client.get(
            f"/profiles/fixture/documents/{document_id}/txt"
        )
        self.assertEqual(owner_export.status_code, 200, owner_export.text)
        self.assertIn(private_answer, owner_export.text)
        self.assertEqual(
            fixture.client.get(f"/profiles/other/documents/{document_id}/txt").status_code,
            404,
        )

        with fixture.store.engine.connect() as connection:
            document = connection.execute(select(m.documents).where(
                m.documents.c.id == document_id
            )).mappings().one()
            audit = connection.execute(select(m.audit).where(
                m.audit.c.action == "APPLICATION_ANSWERS_EXPORTED",
                m.audit.c.entity_id == fixture.application_id,
            )).mappings().one()

        payload = audit["payload"]
        self.assertEqual(payload["document_id"], document_id)
        self.assertEqual(payload["version"], document["version"])
        self.assertEqual(payload["sha256"], document["sha256"]["txt"])
        self.assertEqual(payload["item_count"], 1)
        for marker in (private_question, private_answer, private_source):
            self.assertNotIn(marker, json.dumps(payload, sort_keys=True))

        history = fixture.client.get("/profiles/fixture/audit-history")
        self.assertEqual(history.status_code, 200, history.text)
        events = [event for event in history.json()["events"]
                  if event["type"] == "APPLICATION_ANSWERS_EXPORTED"]
        self.assertEqual(len(events), 1)
        for marker in (private_question, private_answer, private_source):
            self.assertNotIn(marker, json.dumps(events, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
