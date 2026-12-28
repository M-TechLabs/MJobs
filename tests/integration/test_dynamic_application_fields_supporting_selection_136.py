"""Issue #136: dynamic-field readback tracks supporting revisions and form revision.

Normal mock-ATS dynamic-field readback must not report READY from a preflight
validated before a selected supporting document changed or was withdrawn, or
before a selected form revision changed.  Refusals are read-only: earlier
preflight receipts, user selections/edits and application progress survive
store reopen.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.form_analysis import analyze_questionnaire
from services.applications.mock_adapter import _include_question_shape
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
    questionnaire_fingerprint,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class DynamicFieldsSupportingSelection136Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-dynamic-supporting-136-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "readback.db"
        self.store = Store(f"sqlite:///{self.db_path.as_posix()}")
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
        self.app = create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.detail_url = (
            f"/profiles/fixture/applications/{self.application_id}"
        )
        self.fields_url = self.detail_url + "/dynamic-fields"
        self.support_url = self.detail_url + "/supporting-documents"

    def _reopen(self):
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.db_path.as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.app = create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def _upload_support(self, marker: str):
        response = self.client.post(
            "/profiles/fixture/document-library",
            content=f"Synthetic supporting evidence {marker}.".encode("utf-8"),
            headers={
                "Content-Type": "text/plain",
                "X-Filename": f"supporting-{marker}.txt",
                "X-Document-Kind": "SUPPORTING_DOCUMENT",
                "X-Document-Label": f"Synthetic supporting {marker}",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _select_support(self, revision_ids, request_id):
        return self.client.put(self.support_url, json={
            "revision_ids": revision_ids, "request_id": request_id,
        })

    def _persist_passing_preflight(self, *, revised=False):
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
        questionnaire = {
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": route["requisition"],
            "revision": 2 if revised else 1,
            "questions": [
                {"id": "name", "label": "Name", "tag": "input",
                 "input_type": "text", "required": True,
                 "requirements": {"profile_paths": ["name"]}},
                {"id": "email", "label": "Email", "tag": "input",
                 "input_type": "text", "required": True,
                 "requirements": {"profile_paths": ["email"]}},
                {"id": "resume", "label": "Resume", "tag": "input",
                 "input_type": "file", "required": True,
                 "requirements": {"document_kinds": ["resume"]}},
                {"id": "cover-letter", "label": "Cover letter", "tag": "input",
                 "input_type": "file", "required": True,
                 "requirements": {"document_kinds": ["cover-letter"]}},
                {"id": "country", "label": "Country", "tag": "select",
                 "required": False, "options": ["United States", "Canada"]},
                {"id": "region", "label": "State or province", "tag": "select",
                 "required": False, "options": ["Oklahoma", "Texas"],
                 "condition": {"question_id": "country",
                               "equals": "United States"},
                 "options_by": {"question_id": "country", "choices": {
                     "United States": ["Oklahoma"],
                     "Canada": ["Ontario"],
                 }}},
            ],
        }
        profile = self.store.profile(
            application["profile_id"], application["profile_version"],
        )
        fingerprint = questionnaire_fingerprint(questionnaire)
        result = build_preflight_result(
            profile, route, questionnaire, document_kinds,
            application_id=self.application_id,
            review_profile_answers=profile["answers"],
        )
        self.assertEqual(result["result"], "PASS", result)
        self.assertEqual(result["metadata_fingerprint"], fingerprint)
        result["document_version"] = application["document_version"]
        _include_question_shape(
            result, questionnaire, analyze_questionnaire(questionnaire),
        )
        persist_preflight(self.store, self.application_id, result)
        stored = latest_preflight(self.store, self.application_id)
        self.assertTrue(stored["is_current"])
        return stored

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
            operations = connection.execute(select(func.count()).select_from(
                m.operations).where(
                m.operations.c.entity_id == self.application_id,
            )).scalar_one()
            preflights = list(connection.execute(select(
                m.audit.c.id, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings())
            selections = list(connection.execute(select(
                m.audit.c.id, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action.in_([
                    "APPLICATION_SUPPORTING_DOCUMENTS_SELECTED",
                    "APPLICATION_FIXTURE_SUPPORTING_DOCUMENTS_SELECTED",
                ]),
            ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings())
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
            "preflights": preflights,
            "selections": selections,
        }

    def test_selected_supporting_change_makes_readback_stale_and_preserves_progress(self):
        first = self._upload_support("first")
        selected = self._select_support(
            [first["revision_id"]], "support-first",
        )
        self.assertEqual(selected.status_code, 200, selected.text)
        preflight = self._persist_passing_preflight()
        before = self._progress()
        initial = self.client.get(self.fields_url)
        self.assertEqual(initial.status_code, 200, initial.text)
        ready = initial.json()
        self.assertNotEqual(ready.get("status"), "REVIEW_REQUIRED")
        self.assertRegex(ready["fingerprint"], r"^[0-9a-f]{64}$")
        current = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": ready["fingerprint"]},
        )
        self.assertEqual(current.status_code, 200, current.text)

        second = self._upload_support("second")
        changed = self._select_support(
            [second["revision_id"]], "support-second",
        )
        self.assertEqual(changed.status_code, 200, changed.text)

        for params in ({}, {"expected_fingerprint": ready["fingerprint"]}):
            with self.subTest(params=params):
                refused = self.client.get(self.fields_url, params=params)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(
                    refused.json()["detail"]["code"],
                    "DYNAMIC_FIELDS_STALE",
                )
                self.assertNotIn("fields", refused.json()["detail"])
        self.assertEqual(
            latest_preflight(self.store, self.application_id)["event_id"],
            preflight["event_id"],
        )
        after = self._progress()
        self.assertEqual(after["application"], before["application"])
        self.assertEqual(after["documents"], before["documents"])
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(after["operations"], 0)
        self.assertEqual(after["preflights"], before["preflights"])
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [second["revision_id"]],
        )

        self._reopen()
        reopened = self.client.get(self.fields_url)
        self.assertEqual(reopened.status_code, 409, reopened.text)
        self.assertEqual(
            reopened.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
        )
        preserved = self._progress()
        self.assertEqual(preserved["application"], before["application"])
        self.assertEqual(preserved["preflights"], before["preflights"])
        self.assertEqual(preserved["selections"][-1]["payload"]["request_id"],
                         "support-second")
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [second["revision_id"]],
        )

    def test_withdrawn_selected_supporting_revision_never_reports_ready(self):
        support = self._upload_support("withdrawn")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-withdrawn",
        ).status_code, 200)
        preflight = self._persist_passing_preflight()
        before = self._progress()
        ready = self.client.get(self.fields_url)
        self.assertEqual(ready.status_code, 200, ready.text)
        fingerprint = ready.json()["fingerprint"]

        archived = self.client.post(
            f"/profiles/fixture/document-library/{support['revision_id']}/archive",
            headers={"Idempotency-Key": "withdraw-selected-support"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        view = self.client.get(self.support_url).json()
        self.assertEqual(
            view["unavailable_revision_ids"], [support["revision_id"]],
        )

        for params in ({}, {"expected_fingerprint": fingerprint}):
            refused = self.client.get(self.fields_url, params=params)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                refused.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
            )
        self.assertEqual(
            latest_preflight(self.store, self.application_id)["event_id"],
            preflight["event_id"],
        )
        self.assertEqual(self._progress(), before)

        self._reopen()
        reopened = self.client.get(self.fields_url)
        self.assertEqual(reopened.status_code, 409, reopened.text)
        self.assertEqual(
            self.client.get(self.support_url).json()["unavailable_revision_ids"],
            [support["revision_id"]],
        )
        self.assertEqual(self._progress(), before)

    def test_selected_form_revision_change_invalidates_old_fields_but_keeps_receipts(self):
        first = self._upload_support("revision")
        self.assertEqual(self._select_support(
            [first["revision_id"]], "support-revision",
        ).status_code, 200)
        first_preflight = self._persist_passing_preflight()
        before = self._progress()
        first_fields = self.client.get(self.fields_url)
        self.assertEqual(first_fields.status_code, 200, first_fields.text)
        first_json = first_fields.json()
        self.assertNotEqual(first_json.get("status"), "REVIEW_REQUIRED")

        second_preflight = self._persist_passing_preflight(revised=True)
        self.assertNotEqual(
            second_preflight["event_id"], first_preflight["event_id"],
        )
        stale = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_json["fingerprint"]},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertNotEqual(
            refreshed.json()["fingerprint"], first_json["fingerprint"],
        )
        after = self._progress()
        self.assertEqual(after["application"], before["application"])
        self.assertEqual(after["documents"], before["documents"])
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(after["operations"], 0)
        self.assertEqual(
            [row["id"] for row in after["preflights"]],
            [row["id"] for row in before["preflights"]] + [
                second_preflight["event_id"],
            ],
        )
        self.assertEqual(
            after["preflights"][0]["payload"]["metadata_fingerprint"],
            before["preflights"][0]["payload"]["metadata_fingerprint"],
        )

        self._reopen()
        reopened_stale = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_json["fingerprint"]},
        )
        self.assertEqual(reopened_stale.status_code, 409, reopened_stale.text)
        reopened_current = self.client.get(self.fields_url)
        self.assertEqual(reopened_current.status_code, 200, reopened_current.text)
        self.assertEqual(
            reopened_current.json()["fingerprint"],
            refreshed.json()["fingerprint"],
        )

    def test_corrupt_selected_form_revision_evidence_never_reports_ready(self):
        preflight = self._persist_passing_preflight()
        initial = self.client.get(self.fields_url)
        self.assertEqual(initial.status_code, 200, initial.text)
        first_fingerprint = initial.json()["fingerprint"]
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.audit).where(
                m.audit.c.id == preflight["event_id"],
            )).mappings().one()
            payload = dict(row["payload"])
            snapshot = dict(payload["dynamic_form_metadata"])
            snapshot["scope"] = {**snapshot["scope"], "revision": 2}
            canonical = {
                key: value for key, value in snapshot.items()
                if key != "snapshot_fingerprint"
            }
            snapshot["snapshot_fingerprint"] = hashlib.sha256(
                json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False).encode("utf-8")
            ).hexdigest()
            payload["dynamic_form_metadata"] = snapshot
            connection.execute(update(m.audit).where(
                m.audit.c.id == preflight["event_id"],
            ).values(payload=payload))

        refused = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(refused.status_code, 200, refused.text)
        body = refused.json()
        self.assertEqual(body["status"], "REVIEW_REQUIRED")
        self.assertEqual(body["fields"], [])
        self.assertIsNone(body["fingerprint"])
        self.assertEqual(
            latest_preflight(self.store, self.application_id)["event_id"],
            preflight["event_id"],
        )


if __name__ == "__main__":
    unittest.main()
