"""Issue #136: dynamic-field readback tracks supporting revisions and form revision.

Normal mock-ATS dynamic-field readback must not report READY from a preflight
validated before a selected supporting document changed or was withdrawn, or
before a selected form revision changed.  Refusals are read-only: earlier
preflight receipts, user selections/edits and application progress survive
store reopen.
"""
import hashlib
import json
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, literal, select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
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
from tests.answer_review_fixtures import build_preflight_reviews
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

    def _passing_preflight_result(self, *, revised=False):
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
        return result

    def _persist_passing_preflight(self, *, revised=False):
        result = self._passing_preflight_result(revised=revised)
        persist_preflight(self.store, self.application_id, result)
        stored = latest_preflight(self.store, self.application_id)
        self.assertTrue(stored["is_current"])
        return stored

    def _persist_superseded_required_mappings(self, result, updates):
        superseded = deepcopy(result)
        rows = {row.get("question_id"): row
                for row in superseded.get("mappings", [])
                if isinstance(row, dict)}
        for question_id, change in updates.items():
            row = rows[question_id]
            if callable(change):
                change(row)
            else:
                row.update(change)
        persist_preflight(self.store, self.application_id, superseded)
        return latest_preflight(self.store, self.application_id)

    def _legacy_report(self, *, targets=None):
        application = self.store.application(self.application_id)
        overrides = targets or {}

        def row(field_id, question, kind, required, extra=None):
            row = {
                "field_id": field_id,
                "question": question,
                "type": kind,
                "required": required,
                "visible": True,
                "depends_on": None,
                "options": ["United States", "Canada"] if kind == "select" else [],
                "repeatable": False,
                "type_explicit": True,
                "sensitivity": "STANDARD",
                "ambiguous": False,
                "supported": True,
                "manual_review_required": False,
            }
            if field_id in overrides:
                row.update(overrides[field_id])
            elif extra:
                row.update(extra)
            return row

        return {
            "result": "PASS",
            "reason": None,
            "observed_at": "2026-10-09T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "metadata_fingerprint": "a" * 64,
            "mappings": [
                row("name", "Name", "text", True,
                    {"profile_paths": ["name"]}),
                row("country", "Country", "select", True,
                    {"answer_ids": ["country"]}),
                row("note", "Note", "text", False, {}),
            ],
        }

    def _persist_legacy_report(self, report):
        with self.store.engine.begin() as connection:
            self.store._audit(
                connection, self.application_id,
                "APPLICATION_QUESTION_PREFLIGHT", report,
            )
        return latest_preflight(self.store, self.application_id)

    def _legacy_document_context_report(self, *, name_target="name"):
        application = self.store.application(self.application_id)

        def row(field_id, question, targets):
            return {
                "field_id": field_id,
                "question": question,
                "type": "text",
                "required": True,
                "visible": True,
                "depends_on": None,
                "options": [],
                "repeatable": False,
                "type_explicit": True,
                "sensitivity": "STANDARD",
                "ambiguous": False,
                "supported": True,
                "manual_review_required": False,
                **targets,
            }

        return {
            "result": "PASS",
            "reason": None,
            "observed_at": "2026-10-09T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "metadata_fingerprint": "b" * 64,
            "mappings": [
                row("name", "Name", {"profile_paths": [name_target]}),
                row("resume", "Resume", {"document_kinds": ["resume"]}),
                row("cover-letter", "Cover letter",
                    {"document_kinds": ["cover-letter"]}),
                row("application-id", "Application ID",
                    {"application_context": ["application_id"]}),
            ],
        }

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

    def test_superseded_required_stored_mappings_refuse_old_fingerprint_after_reopen(self):
        support = self._upload_support("mapping-supersede")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-mapping-supersede",
        ).status_code, 200)
        result = self._passing_preflight_result()
        persist_preflight(self.store, self.application_id, result)
        first_preflight = latest_preflight(self.store, self.application_id)
        before = self._progress()
        ready = self.client.get(self.fields_url)
        self.assertEqual(ready.status_code, 200, ready.text)
        first_json = ready.json()
        self.assertNotEqual(first_json.get("status"), "REVIEW_REQUIRED")
        first_fingerprint = first_json["fingerprint"]

        self._reopen()
        # A later stored preflight can supersede required mapping targets while
        # the form metadata fingerprint and selected supporting revision stay
        # unchanged.  The required mapping target for the name question is
        # superseded from profile name to the approved profile email.
        second_preflight = self._persist_superseded_required_mappings(
            result, {"name": {"profile_paths": ["email"]}},
        )
        self.assertNotEqual(
            second_preflight["event_id"], first_preflight["event_id"],
        )

        refused = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(
            refused.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
        )
        self.assertNotIn("fields", refused.json()["detail"])
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_json = refreshed.json()
        self.assertNotEqual(refreshed_json.get("status"), "REVIEW_REQUIRED")
        self.assertRegex(refreshed_json["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(
            refreshed_json["fingerprint"], first_fingerprint,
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
            after["preflights"][0]["payload"],
            before["preflights"][0]["payload"],
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )

        self._reopen()
        reopened_refused = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(reopened_refused.status_code, 409, reopened_refused.text)
        reopened_current = self.client.get(self.fields_url)
        self.assertEqual(reopened_current.status_code, 200, reopened_current.text)
        self.assertEqual(
            reopened_current.json()["fingerprint"],
            refreshed_json["fingerprint"],
        )
        self.assertEqual(self._progress(), after)

    def test_superseded_required_mapping_without_current_target_fails_closed_after_reopen(self):
        support = self._upload_support("mapping-unavailable")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-mapping-unavailable",
        ).status_code, 200)
        result = self._passing_preflight_result()
        persist_preflight(self.store, self.application_id, result)
        first_preflight = latest_preflight(self.store, self.application_id)
        before = self._progress()
        ready = self.client.get(self.fields_url)
        self.assertEqual(ready.status_code, 200, ready.text)
        self.assertNotEqual(ready.json().get("status"), "REVIEW_REQUIRED")
        first_fingerprint = ready.json()["fingerprint"]

        self._reopen()
        cases = {
            "unavailable_profile_value": {
                "name": {"profile_paths": ["preferences.salary_expectations"]},
            },
            "unavailable_answer_id": {
                "name": {"profile_paths": [], "answer_ids": ["withdrawn-answer"]},
            },
            "empty_required_mapping": {
                "resume": {"document_kinds": []},
            },
        }
        empty = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "fingerprint": None,
            "status": "REVIEW_REQUIRED",
            "fields": [],
        }
        for name, updates in cases.items():
            with self.subTest(case=name):
                superseded = self._persist_superseded_required_mappings(
                    result, updates,
                )
                self.assertNotEqual(
                    superseded["event_id"], first_preflight["event_id"],
                )
                for params in ({}, {"expected_fingerprint": first_fingerprint}):
                    refused = self.client.get(self.fields_url, params=params)
                    self.assertEqual(refused.status_code, 200, refused.text)
                    self.assertEqual(refused.json(), empty)
                    self.assertNotIn("Name", refused.text)
                    self.assertNotIn("Country", refused.text)

        with self.store.engine.connect() as connection:
            preflight_ids = [
                row["id"] for row in connection.execute(select(
                    m.audit.c.id,
                ).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()
            ]
        after = self._progress()
        self.assertEqual(after["application"], before["application"])
        self.assertEqual(after["documents"], before["documents"])
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(after["operations"], 0)
        self.assertEqual(
            [row["id"] for row in after["preflights"]],
            [row["id"] for row in before["preflights"]] + preflight_ids[1:],
        )
        self.assertEqual(
            after["preflights"][0]["payload"],
            before["preflights"][0]["payload"],
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )

        self._reopen()
        self.assertEqual(self.client.get(self.fields_url).json(), empty)
        self.assertEqual(self._progress(), after)

    def test_reopened_legacy_required_target_value_change_refuses_old_fingerprint(self):
        support = self._upload_support("legacy-target")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-legacy-target",
        ).status_code, 200)
        first_preflight = self._persist_legacy_report(self._legacy_report())
        before = self._progress()
        ready = self.client.get(self.fields_url)
        self.assertEqual(ready.status_code, 200, ready.text)
        first_json = ready.json()
        self.assertNotEqual(first_json.get("status"), "REVIEW_REQUIRED")
        first_fingerprint = first_json["fingerprint"]

        self._reopen()
        # An allowed edit that does not change the profile version or any
        # required target value preserves the current fingerprint.
        profile = self.store.profile("fixture")
        switches = deepcopy(profile["preferences"].get("automation_switches") or {})
        switches["discovery_enabled"] = not switches.get("discovery_enabled", True)
        facts = [{
            "id": row.get("fact_id", row["id"]),
            "kind": row.get("kind", "skill"),
            "text": row["text"],
            "source": row["source"],
            "verified": row["verified"],
            "user_approved": row["user_approved"],
            "confidence": row["confidence"],
        } for row in profile.get("facts", [])]
        profile_version = self.store.save_profile({
            **profile,
            "facts": facts,
            "preferences": {
                **profile["preferences"],
                "automation_switches": switches,
            },
        })
        self.assertEqual(profile_version, before["application"]["profile_version"])
        same = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(same.status_code, 200, same.text)
        self.assertEqual(same.json()["fingerprint"], first_fingerprint)

        # Supersede the stored required mapping target values while question ids
        # and the supporting selection stay the same.
        second_preflight = self._persist_legacy_report(self._legacy_report(targets={
            "name": {"profile_paths": ["email"]},
            "country": {"answer_ids": ["remote"]},
        }))
        self.assertNotEqual(
            second_preflight["event_id"], first_preflight["event_id"],
        )
        refused = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(
            refused.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
        )
        self.assertNotIn("fields", refused.json()["detail"])
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_json = refreshed.json()
        self.assertNotEqual(refreshed_json.get("status"), "REVIEW_REQUIRED")
        self.assertNotEqual(
            refreshed_json["fingerprint"], first_fingerprint,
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
            after["preflights"][0]["payload"],
            before["preflights"][0]["payload"],
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )

        self._reopen()
        reopened_old = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(reopened_old.status_code, 409, reopened_old.text)
        reopened = self.client.get(self.fields_url)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            reopened.json()["fingerprint"],
            refreshed_json["fingerprint"],
        )
        self.assertEqual(self._progress(), after)

    def test_reopened_legacy_required_target_unavailable_or_empty_fails_closed(self):
        support = self._upload_support("legacy-unavailable")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-legacy-unavailable",
        ).status_code, 200)
        self._persist_legacy_report(self._legacy_report())
        before = self._progress()
        ready = self.client.get(self.fields_url)
        self.assertEqual(ready.status_code, 200, ready.text)
        self.assertNotEqual(ready.json().get("status"), "REVIEW_REQUIRED")
        first_fingerprint = ready.json()["fingerprint"]
        self._reopen()

        empty = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "fingerprint": None,
            "status": "REVIEW_REQUIRED",
            "fields": [],
        }
        cases = {
            "unavailable_profile_value": {
                "name": {"profile_paths": ["preferences.salary_expectations"]},
            },
            "unavailable_answer_id": {
                "country": {"answer_ids": ["withdrawn-answer"]},
            },
            "empty_required_target": {
                "name": {"profile_paths": []},
            },
        }
        for case, updates in cases.items():
            with self.subTest(case=case):
                self._persist_legacy_report(self._legacy_report(targets=updates))
                for params in ({}, {"expected_fingerprint": first_fingerprint}):
                    refused = self.client.get(self.fields_url, params=params)
                    self.assertEqual(refused.status_code, 200, refused.text)
                    self.assertEqual(refused.json(), empty)
                    self.assertNotIn("Name", refused.text)
                    self.assertNotIn("Country", refused.text)
        after = self._progress()
        self.assertEqual(after["application"], before["application"])
        self.assertEqual(after["documents"], before["documents"])
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(after["operations"], 0)
        self.assertEqual(
            after["preflights"][0]["payload"],
            before["preflights"][0]["payload"],
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )
        self._reopen()
        self.assertEqual(self.client.get(self.fields_url).json(), empty)
        self.assertEqual(self._progress(), after)

    def test_reopened_current_form_tracks_required_value_and_typed_answer_edits(self):
        support = self._upload_support("current-values")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-current-values",
        ).status_code, 200)
        first_preflight = self._persist_legacy_report(self._legacy_report())
        ready = self.client.get(self.fields_url)
        self.assertEqual(ready.status_code, 200, ready.text)
        first_fingerprint = ready.json()["fingerprint"]
        self._reopen()

        current = self.store.profile("fixture")
        answers = [dict(row) for row in current["answers"]]
        for row in answers:
            if row["id"] == "country":
                row["text"] = "Canada"
        new_profile_version = self.store.save_profile({
            **current,
            "name": "Alex Revised",
            "answers": answers,
        })
        stale = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
        )

        current = self.store.profile("fixture")
        answers = [dict(row) for row in current["answers"]]
        for row in answers:
            if row["id"] == "country":
                row["verified"] = True
                row["user_approved"] = True
        new_profile_version = self.store.save_profile({
            **current,
            "answers": answers,
        })

        revised_application_id = prepare(
            self.store, self.store.application(self.application_id)["job_id"],
            "fixture", self.root,
        )
        self.assertEqual(revised_application_id, self.application_id)
        application = self.store.application(self.application_id)
        self.assertEqual(application["profile_version"], new_profile_version)
        self.assertEqual(application["document_version"], 2)
        stale_after_reprepare = self.client.get(self.fields_url)
        self.assertEqual(stale_after_reprepare.status_code, 409)
        self.assertEqual(
            stale_after_reprepare.json()["detail"]["code"],
            "DYNAMIC_FIELDS_STALE",
        )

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
            "revision": 1,
            "questions": [
                {"id": "name", "label": "Name", "tag": "input",
                 "input_type": "text", "required": True,
                 "requirements": {"profile_paths": ["name"]}},
                {"id": "country", "label": "Country", "tag": "select",
                 "required": True, "options": ["United States", "Canada"],
                 "requirements": {"answer_ids": ["country"]}},
                {"id": "note", "label": "Note", "tag": "input",
                 "input_type": "text", "required": False},
            ],
        }
        current_profile = self.store.profile(
            application["profile_id"], application["profile_version"],
        )
        result = build_preflight_result(
            current_profile, route, questionnaire, document_kinds,
            application_id=self.application_id,
            review_profile_answers=current_profile["answers"],
            reviewed_answers=build_preflight_reviews(
                current_profile, self.application_id, route, questionnaire,
                question_ids={"country"},
            ),
        )
        self.assertEqual(result["result"], "PASS", result)
        result["document_version"] = application["document_version"]
        _include_question_shape(
            result, questionnaire, analyze_questionnaire(questionnaire),
        )
        persist_preflight(self.store, self.application_id, result)
        second_preflight = latest_preflight(self.store, self.application_id)
        self.assertNotEqual(
            second_preflight["event_id"], first_preflight["event_id"],
        )
        refreshed_stale = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(refreshed_stale.status_code, 409, refreshed_stale.text)
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_json = refreshed.json()
        self.assertNotEqual(refreshed_json.get("status"), "REVIEW_REQUIRED")
        self.assertNotEqual(
            refreshed_json["fingerprint"], first_fingerprint,
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )
        self.assertEqual(self._progress()["attempts"], 0)
        self.assertEqual(self._progress()["operations"], 0)

        self._reopen()
        reopened = self.client.get(self.fields_url)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            reopened.json()["fingerprint"],
            refreshed_json["fingerprint"],
        )
        self.assertEqual(
            reopened.json()["fields"][0]["id"], "name",
        )

    def test_refreshed_legacy_targets_and_required_document_context_restore_across_reopen(self):
        support = self._upload_support("document-context")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-document-context",
        ).status_code, 200)
        first_preflight = self._persist_legacy_report(
            self._legacy_document_context_report(name_target="name"),
        )
        before = self._progress()
        first_ready = self.client.get(self.fields_url)
        self.assertEqual(first_ready.status_code, 200, first_ready.text)
        self.assertNotEqual(first_ready.json().get("status"), "REVIEW_REQUIRED")
        first_fingerprint = first_ready.json()["fingerprint"]
        with self.store.engine.connect() as connection:
            resume = dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "resume",
                m.documents.c.version == self.store.application(
                    self.application_id)["document_version"],
            )).mappings().one())

        self._reopen()
        second_preflight = self._persist_legacy_report(
            self._legacy_document_context_report(name_target="email"),
        )
        self.assertNotEqual(
            second_preflight["event_id"], first_preflight["event_id"],
        )
        stale_before_unavailable = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": first_fingerprint},
        )
        self.assertEqual(
            stale_before_unavailable.status_code, 409,
            stale_before_unavailable.text,
        )
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_fingerprint = refreshed.json()["fingerprint"]
        self.assertNotEqual(refreshed_fingerprint, first_fingerprint)

        empty = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "fingerprint": None,
            "status": "REVIEW_REQUIRED",
            "fields": [],
        }
        archive_url = (
            f"/profiles/fixture/document-library/{resume['id']}/archive"
        )
        restore_url = (
            f"/profiles/fixture/document-library/{resume['id']}/restore"
        )
        archived = self.client.post(
            archive_url,
            headers={"Idempotency-Key": "archive-required-resume-context"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        self.assertTrue(archived.json()["archived"])
        for params in ({}, {"expected_fingerprint": refreshed_fingerprint},
                       {"expected_fingerprint": first_fingerprint}):
            with self.subTest(phase="archived", params=params):
                refused = self.client.get(self.fields_url, params=params)
                self.assertEqual(refused.status_code, 200, refused.text)
                self.assertEqual(refused.json(), empty)
                self.assertNotIn("Resume", refused.text)
                self.assertNotIn("Application ID", refused.text)

        self._reopen()
        self.assertEqual(self.client.get(self.fields_url).json(), empty)
        restored = self.client.post(
            restore_url,
            headers={"Idempotency-Key": "restore-required-resume-context"},
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertFalse(restored.json()["archived"])
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": first_fingerprint},
            ).status_code,
            409,
        )
        after_restore = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": refreshed_fingerprint},
        )
        self.assertEqual(after_restore.status_code, 200, after_restore.text)
        self.assertEqual(
            after_restore.json()["fingerprint"], refreshed_fingerprint,
        )

        # The selected supporting-document context is a second temporarily
        # unavailable authority that must fail visibly and recover on restore.
        archived_support = self.client.post(
            f"/profiles/fixture/document-library/{support['revision_id']}/archive",
            headers={"Idempotency-Key": "archive-required-support-context"},
        )
        self.assertEqual(archived_support.status_code, 200, archived_support.text)
        for params in ({}, {"expected_fingerprint": refreshed_fingerprint}):
            with self.subTest(phase="support_archived", params=params):
                refused = self.client.get(self.fields_url, params=params)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(
                    refused.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
                )
        self._reopen()
        still_stale = self.client.get(self.fields_url)
        self.assertEqual(still_stale.status_code, 409, still_stale.text)
        restored_support = self.client.post(
            f"/profiles/fixture/document-library/{support['revision_id']}/restore",
            headers={"Idempotency-Key": "restore-required-support-context"},
        )
        self.assertEqual(
            restored_support.status_code, 200, restored_support.text,
        )
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": first_fingerprint},
            ).status_code,
            409,
        )
        recovered = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": refreshed_fingerprint},
        )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(
            recovered.json()["fingerprint"], refreshed_fingerprint,
        )

        # A real allowed automation-switch edit keeps the same profile version
        # and the same refreshed fingerprint across reopen.
        switches_read = self.client.get(
            "/profiles/fixture/automation-switches",
        )
        self.assertEqual(switches_read.status_code, 200, switches_read.text)
        switches_payload = switches_read.json()
        switches = deepcopy(switches_payload["switches"])
        switches["discovery_enabled"] = not switches.get("discovery_enabled", True)
        switches_saved = self.client.put(
            "/profiles/fixture/automation-switches",
            json={
                "expected_version": switches_payload["version"],
                "switches": switches,
            },
        )
        self.assertEqual(switches_saved.status_code, 200, switches_saved.text)
        self.assertEqual(
            self.store.profile("fixture")["version"],
            before["application"]["profile_version"],
        )
        self._reopen()
        switches_after = self.client.get(
            "/profiles/fixture/automation-switches",
        )
        self.assertEqual(switches_after.status_code, 200, switches_after.text)
        self.assertEqual(
            switches_after.json()["switches"]["discovery_enabled"],
            switches["discovery_enabled"],
        )
        valid_after_switches = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": refreshed_fingerprint},
        )
        self.assertEqual(
            valid_after_switches.status_code, 200, valid_after_switches.text,
        )
        self.assertEqual(
            valid_after_switches.json()["fingerprint"],
            refreshed_fingerprint,
        )
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": first_fingerprint},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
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
            after["preflights"][0]["payload"],
            before["preflights"][0]["payload"],
        )

    def test_archived_required_resume_replacement_fails_closed_until_exact_restore(self):
        support = self._upload_support("replacement-resume")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-replacement-resume",
        ).status_code, 200)
        first_preflight = self._persist_legacy_report(
            self._legacy_document_context_report(name_target="name"),
        )
        first_ready = self.client.get(self.fields_url)
        self.assertEqual(first_ready.status_code, 200, first_ready.text)
        first_fingerprint = first_ready.json()["fingerprint"]
        self._reopen()
        second_preflight = self._persist_legacy_report(
            self._legacy_document_context_report(name_target="email"),
        )
        self.assertNotEqual(
            second_preflight["event_id"], first_preflight["event_id"],
        )
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_fingerprint = refreshed.json()["fingerprint"]
        self.assertNotEqual(refreshed_fingerprint, first_fingerprint)
        before = self._progress()
        documents_before = deepcopy(before["documents"])

        with self.store.engine.connect() as connection:
            original_resume = dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "resume",
                m.documents.c.version == self.store.application(
                    self.application_id)["document_version"],
            )).mappings().one())
        archived = self.client.post(
            f"/profiles/fixture/document-library/{original_resume['id']}/archive",
            headers={"Idempotency-Key": "archive-original-required-resume"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)

        replacement_id = hashlib.sha256(
            b"synthetic-issue-136-replacement-resume",
        ).hexdigest()
        replacement_sha = {
            key: hashlib.sha256(
                f"synthetic-replacement-{key}".encode("ascii"),
            ).hexdigest()
            for key in original_resume["sha256"]
        }
        replacement_context = deepcopy(original_resume["generation_context"])
        replacement_context["jd_quality_audit"] = {
            **replacement_context["jd_quality_audit"],
            "document_id": replacement_id,
            "artifact_sha256": replacement_sha,
        }
        replacement = {
            **original_resume,
            "id": replacement_id,
            "sha256": replacement_sha,
            "fact_ids": list(original_resume["fact_ids"]),
            "files": dict(original_resume["files"]),
            "generation_context": replacement_context,
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.documents.insert().values(**replacement))

        empty = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "fingerprint": None,
            "status": "REVIEW_REQUIRED",
            "fields": [],
        }
        self._reopen()
        for params in ({}, {"expected_fingerprint": refreshed_fingerprint},
                       {"expected_fingerprint": first_fingerprint}):
            with self.subTest(phase="replacement_active", params=params):
                refused = self.client.get(self.fields_url, params=params)
                self.assertEqual(refused.status_code, 200, refused.text)
                self.assertEqual(refused.json(), empty)
                self.assertNotIn("Resume", refused.text)

        # Restoring the original while the replacement remains active is an
        # ambiguous same-version selection and must stay fail closed.
        restored = self.client.post(
            f"/profiles/fixture/document-library/{original_resume['id']}/restore",
            headers={"Idempotency-Key": "restore-original-with-replacement"},
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        ambiguous = self.client.get(self.fields_url)
        self.assertEqual(ambiguous.status_code, 200, ambiguous.text)
        self.assertEqual(ambiguous.json(), empty)

        # Withdrawing the replacement leaves exactly the restored original, so
        # exact repair recovers the refreshed fingerprint while the earlier
        # fingerprint remains invalid.
        replacement_archived = self.client.post(
            f"/profiles/fixture/document-library/{replacement_id}/archive",
            headers={"Idempotency-Key": "archive-replacement-resume"},
        )
        self.assertEqual(
            replacement_archived.status_code, 200, replacement_archived.text,
        )
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": first_fingerprint},
            ).status_code,
            409,
        )
        for params in ({}, {"expected_fingerprint": refreshed_fingerprint}):
            with self.subTest(phase="exact_restore", params=params):
                recovered = self.client.get(self.fields_url, params=params)
                self.assertEqual(recovered.status_code, 200, recovered.text)
                self.assertEqual(
                    recovered.json()["fingerprint"],
                    refreshed_fingerprint,
                )
        self._reopen()
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": first_fingerprint},
            ).status_code,
            409,
        )
        reopened = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": refreshed_fingerprint},
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            reopened.json()["fingerprint"], refreshed_fingerprint,
        )
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )
        after = self._progress()
        self.assertEqual(after["application"], before["application"])
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(after["operations"], 0)
        self.assertEqual(after["preflights"], before["preflights"])
        self.assertEqual(after["selections"], before["selections"])
        original_documents = [
            row for row in after["documents"]
            if row.get("id") != replacement_id
        ]
        self.assertEqual(len(original_documents), len(documents_before))

        # Restoring the archived original's row content after a tampered
        # in-place replacement is refused until its exact archived content is
        # put back.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == original_resume["id"],
            ).values(sha256=replacement_sha))
        altered = self.client.get(self.fields_url)
        self.assertEqual(altered.status_code, 200, altered.text)
        self.assertEqual(altered.json(), empty)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == original_resume["id"],
            ).values(sha256=original_resume["sha256"]))
        repaired = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": refreshed_fingerprint},
        )
        self.assertEqual(repaired.status_code, 200, repaired.text)
        self.assertEqual(repaired.json()["fingerprint"], refreshed_fingerprint)

    def test_reviewed_same_version_predecessor_superseded_by_new_validated_revision(self):
        self._reviewed_predecessor_reprepare(legacy_same_version=True)

    def test_reviewed_predecessor_preserved_when_reprepare_advances_revision(self):
        self._reviewed_predecessor_reprepare(legacy_same_version=False)

    def _reviewed_predecessor_reprepare(self, *, legacy_same_version):
        support = self._upload_support("reviewed-predecessor")
        self.assertEqual(self._select_support(
            [support["revision_id"]], "support-reviewed-predecessor",
        ).status_code, 200)
        # An older form confirmation/preflight remains open in the audit trail.
        old_preflight = self._persist_legacy_report(
            self._legacy_document_context_report(name_target="name"),
        )
        old_ready = self.client.get(self.fields_url)
        self.assertEqual(old_ready.status_code, 200, old_ready.text)
        old_fingerprint = old_ready.json()["fingerprint"]

        application = self.store.application(self.application_id)
        profile = self.store.profile("fixture")
        job_response = self.client.get(
            f"/jobs/{application['job_id']}", params={"profile_id": "fixture"},
        )
        self.assertEqual(job_response.status_code, 200, job_response.text)
        job_fingerprint = job_response.json()["cover_letter_preview_fingerprint"]
        preview = self.client.post(
            f"/profiles/fixture/jobs/{application['job_id']}/cover-letter-preview",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": job_fingerprint,
                "style": "warm",
                "length": "concise",
            },
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_text = preview.json()["preview_text"]
        approved = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/cover-letter-reviews",
            json={
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": job_fingerprint,
                "expected_base_document_version": application["document_version"],
                "style": "warm",
                "length": "concise",
                "preview_sha256": hashlib.sha256(
                    preview_text.encode("utf-8"),
                ).hexdigest(),
                "request_id": "issue-136-reviewed-predecessor",
            },
        )
        self.assertEqual(approved.status_code, 201, approved.text)
        reviewed = approved.json()
        self.assertEqual(reviewed["version"], application["document_version"] + 1)
        archived_predecessor = self.client.post(
            f"/profiles/fixture/document-library/{reviewed['document_id']}/archive",
            headers={"Idempotency-Key": "archive-reviewed-predecessor"},
        )
        self.assertEqual(
            archived_predecessor.status_code, 200, archived_predecessor.text,
        )

        current_profile = deepcopy(profile)
        current_profile["facts"] = [{
            "id": row.get("fact_id", row["id"]),
            "kind": row.get("kind", "skill"),
            "text": row["text"],
            "source": row["source"],
            "verified": row["verified"],
            "user_approved": row["user_approved"],
            "confidence": row["confidence"],
        } for row in profile.get("facts", [])] + [{
            "id": "reviewed-supersession-fact",
            "kind": "skill",
            "text": "Rust",
            "source": "issue 136 synthetic fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 95,
        }]
        new_profile_version = self.store.save_profile(current_profile)
        self.assertNotEqual(new_profile_version, profile["version"])
        self._reopen()
        base = self.store.application(self.application_id)
        # Reproduce the old allocator only to create a persisted legacy collision;
        # all subsequent readback and reopen checks use the current code.
        allocator = patch(
            "services.documents.generate.func",
            SimpleNamespace(max=lambda _column: func.max(literal(None))),
        ) if legacy_same_version else nullcontext()
        with allocator:
            reprepared = self.client.post(
                f"/profiles/fixture/applications/{self.application_id}/reprepare",
                json={
                    "expected_document_version": base["document_version"],
                    "expected_application_profile_version": base["profile_version"],
                    "expected_profile_version": new_profile_version,
                    "expected_state": base["state"],
                },
            )
        self.assertEqual(reprepared.status_code, 200, reprepared.text)
        repaired = self.store.application(self.application_id)
        self.assertEqual(repaired["profile_version"], new_profile_version)
        self.assertEqual(
            repaired["document_version"], reviewed["version"] + (not legacy_same_version),
        )
        with self.store.engine.connect() as connection:
            cover_rows = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "cover-letter",
                m.documents.c.version == repaired["document_version"],
            )).mappings()]
        expected_cover_id = identity(
            self.application_id, "cover-letter", repaired["document_version"],
        )
        replacement_cover = next(
            row for row in cover_rows if row["id"] == expected_cover_id
        )
        self.assertEqual(len(cover_rows), 2 if legacy_same_version else 1)
        self.assertEqual(
            {row["id"] for row in cover_rows},
            {expected_cover_id, reviewed["document_id"]} if legacy_same_version else {expected_cover_id},
        )
        self.assertEqual(
            replacement_cover["id"],
            expected_cover_id,
        )
        self.assertEqual(
            replacement_cover["profile_version"], new_profile_version,
        )
        predecessor = self.client.get(
            "/profiles/fixture/document-library",
            params={"include_archived": True},
        )
        self.assertEqual(predecessor.status_code, 200, predecessor.text)
        archived_row = next(
            row for row in predecessor.json()["generated"]
            if row["id"] == reviewed["document_id"]
        )
        self.assertTrue(archived_row["archived"])

        refreshed_preflight = self._persist_legacy_report(
            self._legacy_document_context_report(name_target="email"),
        )
        self.assertNotEqual(
            refreshed_preflight["event_id"], old_preflight["event_id"],
        )
        before_views = self._progress()
        stale = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": old_fingerprint},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(
            stale.json()["detail"]["code"], "DYNAMIC_FIELDS_STALE",
        )
        refreshed = self.client.get(self.fields_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        refreshed_json = refreshed.json()
        self.assertNotEqual(
            refreshed_json.get("status"), "REVIEW_REQUIRED",
        )
        refreshed_fingerprint = refreshed_json["fingerprint"]
        self.assertNotEqual(refreshed_fingerprint, old_fingerprint)
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": refreshed_fingerprint},
            ).json(),
            refreshed_json,
        )
        self.assertEqual(self._progress(), before_views)

        self._reopen()
        self.assertEqual(
            self.client.get(
                self.fields_url,
                params={"expected_fingerprint": old_fingerprint},
            ).status_code,
            409,
        )
        reopened = self.client.get(
            self.fields_url,
            params={"expected_fingerprint": refreshed_fingerprint},
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json(), refreshed_json)
        self.assertEqual(self._progress(), before_views)
        self.assertEqual(
            self.client.get(self.support_url).json()["selected_revision_ids"],
            [support["revision_id"]],
        )
        self.assertEqual(
            [row["id"] for row in before_views["preflights"]],
            [old_preflight["event_id"], refreshed_preflight["event_id"]],
        )
        stored_old = before_views["preflights"][0]["payload"]
        for key in ("result", "profile_version", "document_version",
                    "route_id", "metadata_fingerprint", "mappings"):
            self.assertEqual(stored_old.get(key), old_preflight.get(key))
        self.assertEqual(before_views["attempts"], 0)
        self.assertEqual(before_views["operations"], 0)


if __name__ == "__main__":
    unittest.main()
