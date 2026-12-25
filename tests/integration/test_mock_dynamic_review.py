"""Review-always policy blocks mock dynamic auto-fill before browser or consent.

Known conditional controls used to require durable, input-bound consent before
dry-run. Saved answers now always require review, so every mock application
stops at the review-required preflight gate before conditional fields are
observed, auto-filled, or consented to.
"""
from pathlib import Path
import copy
import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter, mock_dynamic_review
from services.applications.form_analysis import analyze_questionnaire
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import latest_preflight, persist_preflight, questionnaire_fingerprint
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import (
    assert_no_mock_side_effects,
    assert_review_gate,
    assert_review_required_application,
)
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.answer_approval_fixtures import approved_preflight

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class MockDynamicReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-dynamic-review-")
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = copy.deepcopy(PROFILE)
        profile["answers"].append({"id": "state", "question": "State or province",
            "text": "Oklahoma", "source": "fictional-test-profile", "verified": True,
            "user_approved": True, "confidence": 100})
        self.store.save_profile(profile)
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        self.application_id = prepare(self.store, self.store.jobs("fixture")[0]["id"], "fixture", self.root)
        with self.store.engine.begin() as connection:
            app = self.store.application(self.application_id)
            route = connection.execute(select(m.routes).where(m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=f"{self.origin}/ats/apply/{route['requisition']}?dynamic=known"))
        self.client = TestClient(create_app(self.store, self.origin, self.root, operation_mode="FIXTURE"))
        self.path = f"/profiles/fixture/applications/{self.application_id}/mock-dynamic-review"

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.fixture.__exit__(None, None, None)
        self.temp.cleanup()

    def run_application(self, *, submit=False):
        return apply_mock(self.store, self.application_id, self.origin, self.root, submit=submit)

    def assert_blocked(self, *, submit=False, question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER"):
        application = self.run_application(submit=submit)
        report = assert_review_required_application(
            application, self.store, self.application_id,
            question_id=question_id, reason=reason,
        )
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)
        return application, report

    def preview(self):
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertIs(preview["ready"], False)
        self.assertIs(preview["submission_enabled"], False)
        self.assertEqual(preview["fields"], [])
        self.assertIsNone(preview["shape_choice"])
        return preview

    def build_shape_preflight(self):
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
        questionnaire = httpx.get(
            f"{self.origin}/ats/questions/{route['requisition']}?dynamic=known", trust_env=False).json()
        for question in questionnaire.get("questions", []):
            if question.get("id") == "country":
                question.update({"type": "select", "tag": "select",
                                 "input_type": "select-one",
                                 "options": ["United States", "Canada"]})
        profile = self.store.profile(application["profile_id"])
        preflight = approved_preflight(profile, route, questionnaire,
            {"resume", "cover-letter"}, application_id=self.application_id)
        preflight["metadata_fingerprint"] = questionnaire_fingerprint(questionnaire)
        mock_adapter._include_question_shape(
            preflight, questionnaire, analyze_questionnaire(questionnaire))
        for row in preflight.get("mappings", []):
            if row.get("question_id") == "region":
                row.update({"required": False, "optional": True,
                            "optional_sections": ["details"]})
        preflight.update({"profile_version": application["profile_version"],
                          "document_version": application["document_version"],
                          "route_id": application["route_id"]})
        persist_preflight(self.store, self.application_id, preflight)
        return preflight

    def observe_manual_shape(self):
        preflight = self.build_shape_preflight()
        observed = mock_dynamic_review.observe(self.store, self.application_id, preflight, [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "repeatable": False, "optional": True, "optional_section_id": "details",
            "visible": True, "conditional": True,
        }])
        return observed, preflight

    def shape_review_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "MOCK_DYNAMIC_SHAPE_REVIEWED")).scalar_one()

    def observation_payloads(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == mock_dynamic_review.ACTION,
            ).order_by(m.audit.c.timestamp.asc(), m.audit.c.id.asc())).scalars().all()

    def record_review(self, problem, preflight):
        # Drive the real adapter recording path from the current application state, passing the
        # in-memory preflight as apply_mock does, not the persisted projection.
        state = self.store.application(self.application_id)["state"]
        if state != "FILLING":
            self.store.transition(self.application_id, [state], "FILLING", "FILL_LOCATION")
        return mock_adapter._record_dynamic_review(self.store, self.application_id, preflight, problem)

    def test_manual_shape_choice_is_scoped_idempotent_and_never_submits(self):
        application, report = self.assert_blocked()
        self.assertEqual(application["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
        assert_review_gate(report, question_id="country")
        preview = self.preview()
        self.assertIsNone(preview["shape_choice"])
        self.assertIsNone(preview["latest_shape_review"])
        candidate_fingerprint = "a" * 64
        request = {"request_id": "shape-choice-1", "fingerprint": candidate_fingerprint,
                   "choice": {"version": 1, "optional_sections": ["details"],
                              "repeatable_groups": []}, "acknowledged": True}
        first = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(first.status_code, 409, first.text)
        replay = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(replay.status_code, 409, replay.text)
        self.assertEqual(self.shape_review_count(), 0)
        self.assertIsNone(self.client.get(self.path).json()["latest_shape_review"])
        self.assertIsNone(self.client.get(self.path).json()["latest_review"])
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)

    def test_real_recording_path_keeps_durable_requirement_through_unavailable_and_empty_observations(self):
        application, _ = self.assert_blocked()
        self.assertEqual(application["state"], "REVIEW_REQUIRED")
        preflight = latest_preflight(self.store, self.application_id)
        assert_review_gate(preflight)
        self.assertFalse(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        region = {"question_id": "region", "id": "region", "name": "region",
                  "tag": "select", "input_type": "select-one", "required": False,
                  "repeatable": False, "optional": True, "optional_section_id": "details",
                  "visible": True, "conditional": True}
        state_required = {"question_id": "state", "id": "state", "name": "state", "tag": "select",
                          "input_type": "select-one", "required": True, "repeatable": False,
                          "optional": False, "visible": True, "conditional": True}

        shape_preflight = self.build_shape_preflight()
        assert_review_gate(shape_preflight)
        self.assertIsNone(mock_dynamic_review._shape_choice_details(
            self.store.profile("fixture"), shape_preflight, [state_required]))
        # 1. A valid shape observation records structure but never an auto-fill choice.
        self.record_review({"reason": "MOCK_DYNAMIC_SHAPE_REVIEW_REQUIRED", "question_id": "region",
                            "fields": [region], "shape_observation": True}, shape_preflight)
        payloads = self.observation_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertTrue(payloads[0]["shapes"])
        self.assertIsNone(payloads[0]["fields"])
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        preview = mock_dynamic_review.preview(self.store, "fixture", self.application_id)
        self.assertIsNone(preview["shape_choice"])
        self.assertIs(preview["ready"], False)

        # 2. Inspection unavailable after the shape: REVIEW_REQUIRED, no new row, audit intact.
        before = self.observation_payloads()
        unavailable = self.record_review({"reason": "DYNAMIC_FORM_STATE_UNAVAILABLE",
                                          "question_id": "dynamic-form"}, shape_preflight)
        self.assertEqual(unavailable["state"], "REVIEW_REQUIRED")
        self.assertEqual(self.observation_payloads(), before)
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))

        # 3. Legitimately empty latest observation: recorded, but no consent is offered.
        self.record_review({"reason": "MOCK_DYNAMIC_SHAPE_REVIEW_REQUIRED", "question_id": "dynamic-form",
                            "fields": [], "shape_observation": True}, shape_preflight)
        payloads = self.observation_payloads()
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[-1]["shapes"], [])
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        preview = mock_dynamic_review.preview(self.store, "fixture", self.application_id)
        self.assertIsNone(preview["shape_choice"])
        self.assertIs(preview["submission_enabled"], False)

        # 4. Fields-only observation: stored structure never becomes an auto-fill value.
        fingerprint = shape_preflight["metadata_fingerprint"]
        with self.store.engine.begin() as connection:
            self.store._audit(connection, self.application_id, mock_dynamic_review.ACTION, {
                "version": 1, "context": mock_dynamic_review._context(
                    self.store, "fixture", self.application_id)[1],
                "metadata_fingerprint": fingerprint,
                "fields": [{"question_id": "state", "label": "State or province",
                            "answer_id": "state", "control_id": "state", "control_name": "state",
                            "options": [{"label": "Oklahoma", "value": "oklahoma"}],
                            "condition": {"question_id": "country", "equals": "United States"}}],
                "shapes": [], "shape_controls": [], "submission_enabled": False})
        payloads = self.observation_payloads()
        self.assertEqual(len(payloads), 3)
        self.assertTrue(payloads[-1]["fields"])
        self.assertEqual(payloads[-1]["shapes"], [])
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        self.assertIs(self.client.get(self.path).json()["submission_enabled"], False)
        self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, shape_preflight, [region]))

    def test_fresh_exact_shape_consent_satisfies_run_without_erasing_historical_requirement(self):
        application, _ = self.assert_blocked()
        observed, preflight = self.observe_manual_shape()
        self.assertIsNone(observed["shape_choice"])
        self.assertFalse(observed["ready"])
        self.assertTrue(observed["blockers"])
        self.assertIn("MOCK_DYNAMIC_FIELDS_UNSUPPORTED", observed["blockers"])
        # Structure can be observed, but no auto-fill choice or consent is offered.
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        request = {"request_id": "shape-choice-historical-1", "fingerprint": observed["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"], "repeatable_groups": []},
                   "acknowledged": True}
        refused = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(self.shape_review_count(), 0)
        self.assertIsNone(self.client.get(self.path).json()["shape_choice"])
        self.assertIsNone(self.client.get(self.path).json()["latest_shape_review"])
        self.assertIs(self.client.get(self.path).json()["submission_enabled"], False)
        assert_review_gate(preflight)
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)
        self.assertEqual(application["state"], "REVIEW_REQUIRED")

    def test_typed_authority_accepts_real_producer_and_refuses_tampered_snapshots(self):
        self.observe_manual_shape()
        current = mock_dynamic_review.latest_preflight(self.store, self.application_id)
        self.assertIsNotNone(mock_dynamic_review._shape_authority(current))

        def producer_digest(snapshot):
            canonical = {key: value for key, value in snapshot.items() if key != "snapshot_fingerprint"}
            return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                                             separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()

        def corrupted(change, *, redigest):
            typed = copy.deepcopy(current)
            snapshot = typed["dynamic_form_metadata"]
            change(snapshot)
            if redigest:
                snapshot["snapshot_fingerprint"] = producer_digest(snapshot)
            return typed

        refused = {
            "boolean_schema_version": corrupted(lambda s: s.update(schema_version=True), redigest=True),
            "other_schema_version": corrupted(lambda s: s.update(schema_version=2), redigest=True),
            "metadata_fingerprint_mismatch": corrupted(lambda s: s.update(fingerprint="b" * 64), redigest=True),
            "tampered_digest_values_agree": corrupted(
                lambda s: s.update(snapshot_fingerprint="c" * 64), redigest=False),
            "coherent_value_rewrite_without_digest": corrupted(
                lambda s: s["fields"][0].update(supported=not s["fields"][0]["supported"]), redigest=False),
        }
        for name, typed in refused.items():
            with self.subTest(name=name):
                self.assertIsNone(mock_dynamic_review._shape_authority(typed))

    def test_same_shape_post_consent_matches_current_and_stale_or_malformed_refuses(self):
        observed, preflight = self.observe_manual_shape()
        controls = [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "repeatable": False, "optional": True, "optional_section_id": "details",
            "visible": True, "conditional": True,
        }]
        self.assertIsNone(observed["shape_choice"])
        self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        request = {"request_id": "shape-choice-same-1", "fingerprint": observed["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"],
                              "repeatable_groups": []}, "acknowledged": True}
        refused = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(refused.status_code, 409, refused.text)
        current = self.client.get(self.path).json()
        self.assertIsNone(current["shape_choice"])
        self.assertIsNone(current["latest_shape_review"])
        self.assertFalse(current["submission_enabled"])
        self.assertEqual(self.shape_review_count(), 0)
        bad_controls = [None, [], [None], controls + [controls[0]],
                        [{**controls[0], "visible": False}],
                        [{**controls[0], "optional": False}],
                        [{**controls[0], "question_id": "unknown"}]]
        for bad in bad_controls:
            with self.subTest(controls=bad):
                self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
                    self.store, self.application_id, preflight, bad))
        self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, None, controls))
        with self.store.engine.begin() as connection:
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=route["url"] + "&changed=1"))
        stale = self.client.get(self.path).json()
        self.assertFalse(stale["ready"])
        self.assertIsNone(stale["shape_choice"])
        self.assertIsNone(stale["latest_shape_review"])
        self.assertFalse(stale["submission_enabled"])
        self.assertEqual(self.shape_review_count(), 0)
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)

    def test_malformed_shape_receipt_state_fails_closed_without_submission(self):
        observed, preflight = self.observe_manual_shape()
        controls = [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "repeatable": False, "optional": True, "optional_section_id": "details",
            "visible": True, "conditional": True,
        }]
        self.assertIsNone(observed["shape_choice"])
        request = {"request_id": "shape-choice-malformed-1", "fingerprint": observed["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"],
                              "repeatable_groups": []}, "acknowledged": True}
        self.assertEqual(self.client.post(self.path + "/shape-choice", json=request).status_code, 409)
        # No shape-review row exists to forge; malformed rows still cannot authorize a fill.
        with self.store.engine.begin() as connection:
            self.store._audit(connection, self.application_id,
                              mock_dynamic_review.SHAPE_REVIEW_ACTION, "not-a-mapping")
        mutations = [
            "not-a-mapping",
            {"version": 1, "fingerprint": "0" * 64, "choice": {"optional_sections": "bad"},
             "acknowledged": True, "submission_enabled": False},
            {"version": 1, "fingerprint": observed["fingerprint"],
             "choice": {"optional_sections": ["details"], "repeatable_groups": []},
             "acknowledged": False, "submission_enabled": False},
            {"version": 1, "fingerprint": observed["fingerprint"],
             "choice": {"optional_sections": ["details"], "repeatable_groups": []},
             "acknowledged": True, "submission_enabled": True},
        ]
        for malformed in mutations:
            with self.subTest(case=malformed):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action == mock_dynamic_review.SHAPE_REVIEW_ACTION,
                    ).values(payload=malformed))
                self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
                    self.store, self.application_id, preflight, controls))
                current = self.client.get(self.path).json()
                self.assertIsNone(current["latest_shape_review"])
                self.assertFalse(current["submission_enabled"])
                self.assertEqual(self.shape_review_count(), 1)
                assert_no_mock_side_effects(self.origin, self.store, self.application_id)

    def test_review_survives_reopen_and_resumes_to_dry_run_without_submission(self):
        application, report = self.assert_blocked()
        assert_review_gate(report)
        preview = self.preview()
        self.assertIsNone(preview["latest_review"])
        self.assertIsNone(preview["shape_choice"])
        self.assertEqual(preview["observations"], [])
        request = {"request_id": "review-conditional-1", "fingerprint": preview["fingerprint"],
                   "acknowledged": True}
        refused = self.client.post(self.path, json=request)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.client.close(); self.store.engine.dispose()
        self.store = Store(self.url)
        self.client = TestClient(create_app(self.store, self.origin, self.root, operation_mode="FIXTURE"))
        self.assertIsNone(self.client.get(self.path).json()["latest_review"])
        result = self.run_application()
        reopened_report = assert_review_required_application(
            result, self.store, self.application_id,
            question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        assert_review_gate(reopened_report)
        self.assertEqual(self.observation_payloads(), [])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})
        self.assertEqual(httpx.get(self.origin + "/ats/receipts/" + self.application_id).json(),
                         {"status": "not_found"})

    def test_dry_run_review_never_authorizes_even_mock_submission(self):
        application, report = self.assert_blocked(submit=True)
        self.assertEqual(application["state"], "REVIEW_REQUIRED")
        assert_review_gate(report, question_id="country")
        self.assertIsNone(application["confirmation"])
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

    def test_foreign_scope_unacknowledged_and_changed_route_cannot_reuse_review(self):
        application, report = self.assert_blocked()
        preview = self.preview()
        foreign = self.path.replace("/fixture/", "/other/")
        self.assertEqual(self.client.get(foreign).status_code, 404)
        self.assertEqual(self.client.post(self.path, json={"request_id": "no-consent",
            "fingerprint": preview["fingerprint"], "acknowledged": False}).status_code, 422)
        with self.store.engine.begin() as connection:
            app = self.store.application(self.application_id)
            route = connection.execute(select(m.routes).where(m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(url=route["url"]+"&changed=1"))
        stale = self.client.get(self.path).json()
        self.assertFalse(stale["ready"])
        self.assertIsNone(stale["latest_review"])
        changed_route_report = assert_review_required_application(
            application, self.store, self.application_id, question_id="country")
        assert_review_gate(changed_route_report)
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)

    def test_changed_document_or_current_profile_invalidates_saved_consent(self):
        application, report = self.assert_blocked()
        preview = self.preview()
        self.assertIsNone(preview["latest_review"])
        with self.store.engine.begin() as connection:
            document = connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id)).mappings().first()
            connection.execute(update(m.documents).where(m.documents.c.id == document["id"]).values(
                sha256={**document["sha256"], "pdf": "0"*64}))
        self.assertFalse(self.client.get(self.path).json()["ready"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(m.documents.c.id == document["id"]).values(sha256=document["sha256"]))
        profile = self.store.profile("fixture")
        profile["answers"][-1]["user_approved"] = False
        self.store.save_profile(profile)
        current = self.client.get(self.path).json()
        self.assertFalse(current["ready"])
        self.assertIsNone(current["latest_review"])
        self.assertEqual(current["fields"], [])
        stale = self.client.post(self.path, json={"request_id": "stale-review", "fingerprint": preview["fingerprint"],
                                                "acknowledged": True})
        self.assertEqual(stale.status_code, 409)
        assert_review_gate(report)
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)
        self.assertEqual(application["state"], "REVIEW_REQUIRED")

    def test_changed_questionnaire_and_options_require_new_observation(self):
        application, report = self.assert_blocked()
        original = mock_adapter._read_questionnaire
        def changed(client, route):
            questionnaire = original(client, route)
            questionnaire["revision"] += 1
            for field in questionnaire["questions"]:
                if field["id"] == "region":
                    field["options"] = ["Oklahoma", "Texas", "Kansas"]
            return questionnaire
        with patch.object(mock_adapter, "_read_questionnaire", changed):
            changed_application = self.run_application()
        changed_report = assert_review_required_application(
            changed_application, self.store, self.application_id, question_id="country")
        assert_review_gate(changed_report)
        current = self.client.get(self.path).json()
        self.assertFalse(current["ready"])
        self.assertIsNone(current["latest_review"])
        self.assertIsNone(current["shape_choice"])
        assert_no_mock_side_effects(self.origin, self.store, self.application_id)
        self.assertEqual(application["state"], "REVIEW_REQUIRED")

    def test_unknown_fields_never_receive_conditional_consent(self):
        with self.store.engine.begin() as connection:
            app = self.store.application(self.application_id)
            route = connection.execute(select(m.routes).where(m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=route["url"].replace("dynamic=known", "dynamic=unknown")))
        application, report = self.assert_blocked()
        assert_review_gate(report)
        self.assertFalse(self.client.get(self.path).json()["ready"])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})
        self.assertEqual(application["state"], "REVIEW_REQUIRED")


if __name__ == "__main__":
    unittest.main()
