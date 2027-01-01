"""Issue #136: stale or withdrawn profile input preserves application progress.

A prepared application's passing question preflight becomes stale when the
owner withdraws approved profile input in a newer profile version.  Ordinary
application detail and dynamic-fields readback must not expose stale field
metadata or rewrite application progress; the dynamic-fields route reports
DYNAMIC_FIELDS_STALE while state, trace, documents, attempts, operations and
prior application audit evidence stay unchanged.
"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.answer_review_gate import (
    active_application_answer_reviews,
)
from services.applications.mock_adapter import _read_questionnaire
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
    questionnaire_fingerprint,
)
from services.discovery.pipeline import MockClient, discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class DynamicFieldsStaleWithdrawn136Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-stale-withdrawn-136-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'readback.db').as_posix()}"
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.server = fixture_server()
        self.origin = self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(
            row for row in self.store.jobs("fixture")
            if row["requisition"] == "B"
        )
        self.application_id = prepare(
            self.store, job["id"], "fixture", self.root,
        )

    def _progress(self):
        application = self.store.application(self.application_id)
        documents = application_documents(
            self.store, self.application_id, self.root,
        )
        with self.store.engine.connect() as connection:
            attempts = connection.execute(select(func.count()).select_from(
                m.attempts).where(
                m.attempts.c.application_id == self.application_id,
            )).scalar_one()
            operations = [
                (row["id"], row["state"], row["error"])
                for row in connection.execute(select(m.operations).where(
                    m.operations.c.entity_id == self.application_id,
                ).order_by(m.operations.c.id)).mappings()
            ]
            audit = [
                (row["action"], row["payload"])
                for row in connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == self.application_id,
                ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()
            ]
        return {
            "application": {
                key: application.get(key) for key in (
                    "id", "job_id", "route_id", "profile_id", "profile_version",
                    "document_version", "state", "target", "fact_ids", "trace",
                    "confirmation", "submitted_at",
                )
            },
            "documents": documents,
            "attempts": attempts,
            "operations": operations,
            "application_audit": audit,
        }

    def _persist_passing_preflight(self):
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one())
            document_kinds = {
                row["kind"] for row in connection.execute(select(m.documents).where(
                    m.documents.c.application_id == self.application_id,
                    m.documents.c.version == application["document_version"],
                )).mappings()
            }
        client = MockClient(self.origin)
        try:
            questionnaire = _read_questionnaire(client, route)
        finally:
            client.close()
        record_mock_slot_reviews(
            self.store, self.application_id, self.origin,
            route=route, questionnaire=questionnaire,
        )
        profile = self.store.profile(
            application["profile_id"], application["profile_version"],
        )
        fingerprint = questionnaire_fingerprint(questionnaire)
        reviewed = active_application_answer_reviews(
            self.store,
            application["profile_id"],
            self.application_id,
            profile=profile,
            application=application,
            route=route,
            form_fingerprint=fingerprint,
        )
        result = build_preflight_result(
            profile, route, questionnaire, document_kinds,
            application_id=self.application_id,
            review_profile_answers=profile["answers"],
            reviewed_answers=reviewed,
            review_form_fingerprint=fingerprint,
        )
        self.assertEqual(result["result"], "PASS", result)
        result["document_version"] = application["document_version"]
        persist_preflight(self.store, self.application_id, result)
        stored = latest_preflight(self.store, self.application_id)
        self.assertTrue(stored["is_current"])
        return stored

    def test_withdrawn_answer_stale_readback_preserves_original_progress(self):
        before_preflight = self._persist_passing_preflight()
        before = self._progress()
        current = self.store.profile("fixture")
        self.store.save_profile({
            **current,
            "answers": [
                row for row in current["answers"] if row["id"] != "country"
            ],
        })
        after_profile = self.store.profile("fixture")
        self.assertNotEqual(
            after_profile["version"], before["application"]["profile_version"],
        )
        self.assertEqual(
            self.store.application(self.application_id)["state"], "PREPARED",
        )
        stale = latest_preflight(self.store, self.application_id)
        self.assertFalse(stale["is_current"])
        self.assertEqual(stale["result"], "PASS")

        app = create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            detail_url = f"/profiles/fixture/applications/{self.application_id}"
            detail = client.get(detail_url)
            self.assertEqual(detail.status_code, 200, detail.text)
            body = detail.json()
            self.assertEqual(body["state"], "PREPARED")
            self.assertFalse(body["question_preflight"]["is_current"])
            self.assertEqual(
                body["question_preflight"]["event_id"],
                before_preflight["event_id"],
            )
            fields_url = detail_url + "/dynamic-fields"
            stale_fields = client.get(fields_url)
            self.assertEqual(
                stale_fields.status_code, 409, stale_fields.text,
            )
            self.assertEqual(
                stale_fields.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
            )
            with_expected = client.get(
                fields_url, params={"expected_fingerprint": "a" * 64},
            )
            self.assertEqual(with_expected.status_code, 409)
            self.assertNotIn("United States", stale_fields.text)
            self.assertNotIn("Controlled fictional test application.",
                             stale_fields.text)
            second_detail = client.get(detail_url)
            self.assertEqual(second_detail.status_code, 200, second_detail.text)
            self.assertEqual(
                second_detail.json()["state"], "PREPARED",
            )
        self.assertEqual(self._progress(), before)
        self.assertEqual(
            latest_preflight(self.store, self.application_id)["event_id"],
            before_preflight["event_id"],
        )

    def test_withdrawn_explicit_legal_value_stale_readback_preserves_progress(self):
        current = self.store.profile("fixture")
        explicit = deepcopy(current)
        explicit["preferences"] = {
            **explicit.get("preferences", {}),
            "criminal_history_attestation": "No prior convictions",
        }
        self.store.save_profile(explicit)
        # Re-prepare the application to the explicit legal profile version.
        self.application_id = prepare(
            self.store, self.store.application(self.application_id)["job_id"],
            "fixture", self.root,
        )
        before_preflight = self._persist_passing_preflight()
        before = self._progress()
        prepared = deepcopy(self.store.profile("fixture"))
        prepared["preferences"]["criminal_history_attestation"] = "   "
        self.store.save_profile(prepared)
        self.assertEqual(
            self.store.profile("fixture")["preferences"]
            ["criminal_history_attestation"],
            "",
        )
        app = create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            detail_url = f"/profiles/fixture/applications/{self.application_id}"
            detail = client.get(detail_url)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertFalse(
                detail.json()["question_preflight"]["is_current"],
            )
            fields = client.get(detail_url + "/dynamic-fields")
            self.assertEqual(fields.status_code, 409, fields.text)
            self.assertEqual(
                fields.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
            )
            self.assertNotIn("No prior convictions", fields.text)
        self.assertEqual(self._progress(), before)
        self.assertEqual(
            latest_preflight(self.store, self.application_id)["event_id"],
            before_preflight["event_id"],
        )


if __name__ == "__main__":
    unittest.main()
