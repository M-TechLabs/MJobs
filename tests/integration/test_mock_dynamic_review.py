"""Known conditional controls need durable, input-bound consent before dry-run."""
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
from services.applications.answer_review_gate import record_application_answer_review
from services.applications.form_analysis import analyze_questionnaire
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import build_preflight_result, persist_preflight, questionnaire_fingerprint
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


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
        verify_discovered_jobs(self.store)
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

    def observe(self):
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
        questionnaire = httpx.get(
            f"{self.origin}/ats/questions/{route['requisition']}?dynamic=known",
            trust_env=False).json()
        form_fp = questionnaire_fingerprint(questionnaire)
        record_mock_slot_reviews(
            self.store, self.application_id, self.origin,
            route=route, form_fingerprint=form_fp,
        )
        record_application_answer_review(
            self.store, "fixture", self.application_id,
            question_id="region", question="State or province",
            answer_id="state", form_fingerprint=form_fp, route=route,
        )
        self.assertEqual(self.run_application()["state"], "REVIEW_REQUIRED")
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertTrue(preview["ready"], preview)
        self.assertEqual([(field["label"], field["value"]) for field in preview["fields"]],
                         [("State or province", "Oklahoma")])
        return preview

    def approve(self, preview):
        request = {"request_id": "review-conditional-1", "fingerprint": preview["fingerprint"],
                   "acknowledged": True}
        response = self.client.post(self.path, json=request)
        self.assertEqual(response.status_code, 200, response.text)
        return request, response.json()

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
        preflight = build_preflight_result(profile, route, questionnaire,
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

    def test_manual_shape_choice_is_scoped_idempotent_and_never_submits(self):
        observed, _ = self.observe_manual_shape()
        candidate = observed["shape_choice"]
        self.assertIsNotNone(candidate)
        self.assertFalse(observed["ready"])
        request = {"request_id": "shape-choice-1", "fingerprint": candidate["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"],
                              "repeatable_groups": []}, "acknowledged": True}
        first = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["replayed"])
        replay = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(self.client.get(self.path).json()["latest_shape_review"]["fingerprint"],
                         candidate["fingerprint"])
        self.assertEqual(self.shape_review_count(), 1)

        changed_request = {**request, "choice": {"version": 1,
            "optional_sections": [], "repeatable_groups": []}}
        changed = self.client.post(self.path + "/shape-choice", json=changed_request)
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(self.shape_review_count(), 1)
        with self.store.engine.begin() as connection:
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=route["url"] + "&changed=1"))
        self.assertIsNone(self.client.get(self.path).json()["latest_shape_review"])
        stale = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.shape_review_count(), 1)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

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

    def test_real_recording_path_keeps_durable_requirement_through_unavailable_and_empty_observations(self):
        preflight = self.build_shape_preflight()
        self.assertFalse(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        region = {"question_id": "region", "id": "region", "name": "region",
                  "tag": "select", "input_type": "select-one", "required": False,
                  "repeatable": False, "optional": True, "optional_section_id": "details",
                  "visible": True, "conditional": True}
        state_required = {"question_id": "state", "id": "state", "name": "state", "tag": "select",
                          "input_type": "select-one", "required": True, "repeatable": False,
                          "optional": False, "visible": True, "conditional": True}

        # 1. Valid shape through the real recording path, persisted with the shape.
        self.record_review({"reason": "MOCK_DYNAMIC_SHAPE_REVIEW_REQUIRED", "question_id": "region",
                            "fields": [region], "shape_observation": True}, preflight)
        payloads = self.observation_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertTrue(payloads[0]["shapes"])
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        self.assertIsNotNone(mock_dynamic_review.preview(
            self.store, "fixture", self.application_id)["shape_choice"])

        # 2. Inspection unavailable after the shape: REVIEW_REQUIRED, no new row, audit intact.
        before = self.observation_payloads()
        unavailable = self.record_review({"reason": "DYNAMIC_FORM_STATE_UNAVAILABLE",
                                          "question_id": "dynamic-form"}, preflight)
        self.assertEqual(unavailable["state"], "REVIEW_REQUIRED")
        self.assertEqual(self.observation_payloads(), before)
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))

        # 3. Legitimately empty latest observation: recorded, but the historical requirement stands.
        self.record_review({"reason": "MOCK_DYNAMIC_SHAPE_REVIEW_REQUIRED", "question_id": "dynamic-form",
                            "fields": [], "shape_observation": True}, preflight)
        payloads = self.observation_payloads()
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[-1]["shapes"], [])
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        preview = mock_dynamic_review.preview(self.store, "fixture", self.application_id)
        self.assertIsNone(preview["shape_choice"])
        self.assertIs(preview["submission_enabled"], False)

        # 4. Fields-only latest observation: a fixture row shaped like observe() output with fields
        # and no shapes. Only the lookup semantics are under test here; _fields needs a conditional
        # mapping that this fixture does not build.
        fingerprint = preflight["metadata_fingerprint"]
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

    def test_fresh_exact_shape_consent_satisfies_run_without_erasing_historical_requirement(self):
        observed, preflight = self.observe_manual_shape()
        candidate = observed["shape_choice"]
        self.assertIsNotNone(candidate)
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        request = {"request_id": "shape-choice-historical-1", "fingerprint": candidate["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"], "repeatable_groups": []},
                   "acknowledged": True}
        consent = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(consent.status_code, 200, consent.text)
        # The exact current shape is consented, so the run is satisfied for this observation.
        controls = [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "repeatable": False, "optional": True, "optional_section_id": "details",
            "visible": True, "conditional": True,
        }]
        self.assertTrue(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        # The historical requirement remains, so a later shape-free observation still needs consent.
        self.assertTrue(mock_dynamic_review.has_shape_observation(self.store, self.application_id))
        self.assertIs(self.client.get(self.path).json()["submission_enabled"], False)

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
        candidate = observed["shape_choice"]
        self.assertIsNotNone(candidate)
        self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        request = {"request_id": "shape-choice-same-1", "fingerprint": candidate["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"],
                              "repeatable_groups": []}, "acknowledged": True}
        accepted = self.client.post(self.path + "/shape-choice", json=request)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertTrue(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        current = self.client.get(self.path).json()
        self.assertEqual(current["shape_choice"], candidate)
        self.assertEqual(current["latest_shape_review"]["fingerprint"], candidate["fingerprint"])
        self.assertFalse(current["submission_enabled"])
        self.assertEqual(self.shape_review_count(), 1)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})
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
        self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id,
            {**preflight, "metadata_fingerprint": "a" * 64}, controls))
        self.assertEqual(self.shape_review_count(), 1)
        with self.store.engine.begin() as connection:
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=route["url"] + "&changed=1"))
        self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        stale = self.client.get(self.path).json()
        self.assertIsNone(stale["shape_choice"])
        self.assertIsNone(stale["latest_shape_review"])
        self.assertFalse(stale["submission_enabled"])
        self.assertEqual(self.shape_review_count(), 1)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

    def test_malformed_shape_receipt_state_fails_closed_without_submission(self):
        observed, preflight = self.observe_manual_shape()
        controls = [{
            "question_id": "region", "id": "region", "name": "region",
            "tag": "select", "input_type": "select-one", "required": False,
            "repeatable": False, "optional": True, "optional_section_id": "details",
            "visible": True, "conditional": True,
        }]
        candidate = observed["shape_choice"]
        request = {"request_id": "shape-choice-malformed-1", "fingerprint": candidate["fingerprint"],
                   "choice": {"version": 1, "optional_sections": ["details"],
                              "repeatable_groups": []}, "acknowledged": True}
        self.assertEqual(self.client.post(self.path + "/shape-choice", json=request).status_code, 200)
        self.assertTrue(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == mock_dynamic_review.SHAPE_REVIEW_ACTION,
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).mappings().one()
        original = copy.deepcopy(row["payload"])
        mutations = {
            "repeatable rows malformed": lambda p: p["choice"].update({"repeatable_groups": [
                {"id": "details", "rows": None}]}),
            "optional sections malformed": lambda p: p["choice"].update({"optional_sections": "bad"}),
            "choice fingerprint malformed": lambda p: p["choice"].update({"fingerprint": "0" * 64}),
            "acknowledgement revoked": lambda p: p.update({"acknowledged": False}),
            "submission flag set": lambda p: p.update({"submission_enabled": True}),
            "payload not mapping": None,
        }
        for label, mutate in mutations.items():
            bad = "not-a-mapping" if mutate is None else copy.deepcopy(original)
            if mutate is not None:
                mutate(bad)
            with self.subTest(case=label):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=bad))
                self.assertFalse(mock_dynamic_review.shape_choice_matches_current(
                    self.store, self.application_id, preflight, controls))
                current = self.client.get(self.path).json()
                self.assertIsNone(current["latest_shape_review"])
                self.assertFalse(current["submission_enabled"])
                self.assertEqual(self.shape_review_count(), 1)
                self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                                 {"review": 0, "submit": 0})
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=original))
        self.assertTrue(mock_dynamic_review.shape_choice_matches_current(
            self.store, self.application_id, preflight, controls))
        self.assertEqual(self.shape_review_count(), 1)

    def test_review_survives_reopen_and_resumes_to_dry_run_without_submission(self):
        preview = self.observe()
        self.assertIsNone(preview["latest_review"])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(), {"review": 0, "submit": 0})
        request, receipt = self.approve(preview)
        self.assertFalse(receipt["replayed"])
        self.assertTrue(self.client.post(self.path, json=request).json()["replayed"])
        self.client.close(); self.store.engine.dispose()
        self.store = Store(self.url)
        self.client = TestClient(create_app(self.store, self.origin, self.root, operation_mode="FIXTURE"))
        self.assertEqual(self.client.get(self.path).json()["latest_review"]["fingerprint"], preview["fingerprint"])
        result = self.run_application()
        self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
        self.assertIsNone(result["confirmation"])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(), {"review": 1, "submit": 0})
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.audit.c.payload).where(m.audit.c.action == "MOCK_DYNAMIC_FIELDS_OBSERVED")).scalars().all()
        self.assertTrue(rows)
        # Option values are public form metadata, not the applicant's selection.
        self.assertTrue(all("value" not in field for row in rows for field in row["fields"]))
        self.assertNotIn(PROFILE["email"], __import__('json').dumps(rows))

    def test_dry_run_review_never_authorizes_even_mock_submission(self):
        self.approve(self.observe())
        self.assertEqual(self.run_application(submit=True)["state"], "REVIEW_REQUIRED")
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(), {"review": 0, "submit": 0})

    def test_foreign_scope_unacknowledged_and_changed_route_cannot_reuse_review(self):
        preview = self.observe()
        foreign = self.path.replace("/fixture/", "/other/")
        self.assertEqual(self.client.get(foreign).status_code, 404)
        self.assertEqual(self.client.post(self.path, json={"request_id": "no-consent",
            "fingerprint": preview["fingerprint"], "acknowledged": False}).status_code, 422)
        self.approve(preview)
        with self.store.engine.begin() as connection:
            app = self.store.application(self.application_id)
            route = connection.execute(select(m.routes).where(m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(url=route["url"]+"&changed=1"))
        stale = self.client.get(self.path).json()
        self.assertFalse(stale["ready"])
        self.assertIsNone(stale["latest_review"])
        self.assertEqual(self.run_application()["state"], "REVIEW_REQUIRED")
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(), {"review": 0, "submit": 0})

    def test_changed_document_or_current_profile_invalidates_saved_consent(self):
        preview = self.observe()
        self.approve(preview)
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

    def test_changed_questionnaire_and_options_require_new_observation(self):
        from services.applications import mock_adapter
        self.approve(self.observe())
        original = mock_adapter._read_questionnaire
        def changed(client, route):
            questionnaire = original(client, route)
            questionnaire["revision"] += 1
            for field in questionnaire["questions"]:
                if field["id"] == "region":
                    field["options"] = ["Oklahoma", "Texas", "Kansas"]
            return questionnaire
        with patch.object(mock_adapter, "_read_questionnaire", changed):
            self.assertEqual(self.run_application()["state"], "REVIEW_REQUIRED")
        current = self.client.get(self.path).json()
        self.assertFalse(current["ready"])
        self.assertIsNone(current["latest_review"])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(), {"review": 0, "submit": 0})

    def test_unknown_fields_never_receive_conditional_consent(self):
        with self.store.engine.begin() as connection:
            app = self.store.application(self.application_id)
            route = connection.execute(select(m.routes).where(m.routes.c.id == app["route_id"])).mappings().one()
            connection.execute(update(m.routes).where(m.routes.c.id == route["id"]).values(
                url=route["url"].replace("dynamic=known", "dynamic=unknown")))
        self.assertEqual(self.run_application()["state"], "REVIEW_REQUIRED")
        self.assertFalse(self.client.get(self.path).json()["ready"])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(), {"review": 0, "submit": 0})
