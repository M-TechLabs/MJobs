"""MJ-REQ-150: read-only rule explanation from persisted, current evidence."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app
from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.applications.preflight import build_preflight_result
from services.discovery import pipeline
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE

ORIGIN = "http://127.0.0.1:18742"


class AutoSubmitRuleApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mjobs-auto-submit-rule-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(f"sqlite:///{(root / 'r.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with TestClient(create_mock_app(), base_url=ORIGIN) as fixture:
            def get(request):
                response = fixture.get(str(request.url), follow_redirects=False)
                return httpx.Response(response.status_code, headers=dict(response.headers),
                                      content=response.content)
            with patch.object(pipeline, "SourceTransport",
                              return_value=httpx.MockTransport(get)):
                pipeline.discover(self.store, ORIGIN, "fixture")
        job = self.store.jobs("fixture")[0]
        self.application_id = prepare(self.store, job["id"], "fixture", root)
        client = TestClient(create_app(self.store, ORIGIN, root, operation_mode="FIXTURE"))
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.client = client

    def _row(self, table, column, value):
        with self.store.engine.connect() as c:
            return dict(c.execute(select(table).where(column == value)).mappings().one())

    def _application(self):
        return self._row(m.applications, m.applications.c.id, self.application_id)

    def _set(self, **values):
        with self.store.engine.begin() as c:
            c.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(**values))

    def _preflight(self, **overrides):
        application = self._application()
        payload = {
            "result": "PASS", "reason": None, "missing": [],
            **{key: application[key]
               for key in ("profile_version", "document_version", "route_id")},
            **overrides,
        }
        with self.store.engine.begin() as c:
            c.execute(m.audit.insert().values(
                id=uuid4().hex, entity_id=self.application_id,
                action="APPLICATION_QUESTION_PREFLIGHT", payload=payload, timestamp=now()))

    def _get(self):
        response = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/auto-submit-rule")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["evaluation_only"], True)
        self.assertIs(body["submission_authorized"], False)
        return body, {row["id"]: row for row in body["criteria"]}

    def test_unrecorded_facts_stay_unknown_and_deny(self):
        body, criteria = self._get()
        self.assertFalse(body["rule_passed"])
        self.assertEqual(len(criteria), 7)
        for name in ("application_adapter_confidence", "required_questions_resolved",
                     "sensitive_review_required", "captcha", "source_autosubmit_enabled"):
            self.assertIsNone(criteria[name]["value"], name)
            self.assertEqual(criteria[name]["reason"], "RULE_FACT_UNKNOWN", name)
        self.assertEqual(criteria["match_score"]["basis"], "CURRENT_MATCH")
        self.assertIs(criteria["duplicate_application"]["value"], False)

    def test_current_preflight_supplies_question_facts(self):
        self._preflight()
        _, criteria = self._get()
        self.assertIs(criteria["required_questions_resolved"]["value"], True)
        self.assertIs(criteria["sensitive_review_required"]["value"], False)

    def test_generated_preflight_with_unmapped_required_question_is_unresolved(self):
        application = self._application()
        result = build_preflight_result(
            self.store.profile("fixture"),
            self._row(m.routes, m.routes.c.id, application["route_id"]),
            {"version": 1, "questions": [
                {"id": "why", "label": "Why this role?", "required": True}]},
            set(), application_id=self.application_id)
        self._preflight(**{**result, "document_version": application["document_version"]})
        _, criteria = self._get()
        self.assertIsNot(criteria["required_questions_resolved"]["value"], True)
        self.assertIsNot(criteria["sensitive_review_required"]["value"], False)

    def test_missing_answers_and_pending_review(self):
        self._preflight(result="FAIL", missing=[{"question_id": "q"}],
                        answer_review=[{"question_id": "q", "review_required": True}])
        _, criteria = self._get()
        self.assertIs(criteria["required_questions_resolved"]["value"], False)
        self.assertIs(criteria["sensitive_review_required"]["value"], True)

    def test_preflight_for_other_documents_is_ignored(self):
        self._preflight(document_version=self._application()["document_version"] + 1)
        _, criteria = self._get()
        self.assertEqual(criteria["required_questions_resolved"]["basis"],
                         "NO_CURRENT_PREFLIGHT")
        self.assertIsNone(criteria["required_questions_resolved"]["value"])

    def test_stale_profile_version_discards_match_and_preflight(self):
        self._preflight()
        self.store.save_profile({**PROFILE, "name": "Alex Changed"})
        _, criteria = self._get()
        for name in ("match_score", "required_questions_resolved",
                     "sensitive_review_required"):
            self.assertIsNone(criteria[name]["value"], name)
            self.assertEqual(criteria[name]["basis"], "STALE_PROFILE_VERSION", name)

    def test_recorded_captcha_and_prior_submission_fail(self):
        self._set(state="USER_INTERVENTION_REQUIRED", trace=["CAPTCHA_REQUIRED"])
        _, criteria = self._get()
        self.assertIs(criteria["captcha"]["value"], True)
        self.assertEqual(criteria["captcha"]["reason"], "RULE_FAILED")
        self._set(state="SUBMISSION_UNCONFIRMED", trace=["SUBMITTING"])
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], True)
        self.assertIsNone(criteria["captcha"]["value"])

    def test_other_profile_and_unknown_application_are_not_found(self):
        for path in (f"/profiles/other/applications/{self.application_id}",
                     "/profiles/fixture/applications/unknown"):
            response = self.client.get(path + "/auto-submit-rule")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["detail"]["code"], "APPLICATION_NOT_FOUND")

    def test_read_writes_nothing(self):
        def snapshot():
            with self.store.engine.connect() as c:
                return (c.execute(select(func.count()).select_from(m.audit)).scalar_one(),
                        self._application())
        before = snapshot()
        self._get()
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
