"""MJ-REQ-150: read-only rule explanation from persisted, current evidence."""
from dataclasses import replace
import sqlite3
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
from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.resume_outcomes import bindings as resume_outcome_bindings
from packages.persistence.store import Store, identity, now
from services.applications import adapter_confidence, auto_submit_facts
from services.applications.mock_adapter import _stop_for_detected_barrier
from services.applications.preflight import build_preflight_result
from services.data_export import export_profile_backup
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
        self.root = root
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

    def _set_route_provider(self, provider):
        route_id = self._application()["route_id"]
        with self.store.engine.begin() as c:
            c.execute(update(m.routes).where(
                m.routes.c.id == route_id).values(provider=provider))

    def _save_preferences(self, **updates):
        current = self.store.profile("fixture")
        preferences = {**(current.get("preferences") or {}), **updates}
        version = self.store.save_profile({**PROFILE, "preferences": preferences})
        self._set(profile_version=version)
        return version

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

    def _captcha_observation(self, detected):
        return auto_submit_facts.record_captcha_observation(
            self.store, "fixture", self.application_id, detected=detected)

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
                     "sensitive_review_required", "captcha"):
            self.assertIsNone(criteria[name]["value"], name)
            self.assertEqual(criteria[name]["reason"], "RULE_FACT_UNKNOWN", name)
        self.assertEqual(criteria["application_adapter_confidence"]["basis"],
                         "NO_REGISTERED_ADAPTER")
        source = criteria["source_autosubmit_enabled"]
        self.assertIs(source["value"], False)
        self.assertIs(source["passed"], False)
        self.assertEqual(source["reason"], "RULE_FAILED")
        self.assertEqual(source["basis"], "SOURCE_AUTOSUBMIT_DISABLED")
        self.assertEqual(criteria["match_score"]["basis"], "CURRENT_MATCH")
        self.assertIs(criteria["duplicate_application"]["value"], False)

    def test_current_captcha_free_observation_is_persisted_and_positive(self):
        observation_id = self._captcha_observation(False)
        row = self._row(m.audit, m.audit.c.id, observation_id)
        self.assertEqual(row["action"], "APPLICATION_CAPTCHA_OBSERVATION")
        criterion = self._get()[1]["captcha"]
        self.assertIs(criterion["value"], False)
        self.assertIs(criterion["passed"], True)
        self.assertIsNone(criterion["reason"])
        self.assertEqual(criterion["basis"], "CURRENT_CAPTCHA_OBSERVATION")

    def test_current_detected_captcha_fails_closed(self):
        self._captcha_observation(True)
        criterion = self._get()[1]["captcha"]
        self.assertIs(criterion["value"], True)
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FAILED")

    def test_missing_captcha_observation_remains_unknown(self):
        criterion = self._get()[1]["captcha"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"], "NO_CAPTCHA_OBSERVATION")

    def test_stale_captcha_observation_becomes_unknown(self):
        self._captcha_observation(False)
        application = self._application()
        self._set(document_version=application["document_version"] + 1)
        criterion = self._get()[1]["captcha"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(
            criterion["basis"], "STALE_OR_INVALID_CAPTCHA_OBSERVATION")

    def test_detected_captcha_barrier_records_observation_and_persists_fail_closed(self):
        before = self._application()
        completed = _stop_for_detected_barrier(
            self.store, self.application_id, "CAPTCHA",
            current_state=before["state"])
        self.assertEqual(completed["state"], "USER_INTERVENTION_REQUIRED")
        self.assertEqual(completed["trace"][-1], "CAPTCHA_REQUIRED")

        with self.store.engine.connect() as c:
            rows = c.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_CAPTCHA_OBSERVATION",
            )).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], {
            "schema_version": 1,
            "captcha_detected": True,
            "profile_version": before["profile_version"],
            "document_version": before["document_version"],
            "route_id": before["route_id"],
        })

        stopped = self._get()[1]["captcha"]
        self.assertIs(stopped["value"], True)
        self.assertIs(stopped["passed"], False)
        self.assertEqual(stopped["reason"], "RULE_FAILED")
        self.assertEqual(stopped["basis"], "RECORDED_CAPTCHA_STOP")

        # Even if state later leaves USER_INTERVENTION_REQUIRED without a
        # version change, the persisted observation keeps the rule failing.
        self._set(state="PREPARED", trace=["PREPARED"])
        persisted = self._get()[1]["captcha"]
        self.assertIs(persisted["value"], True)
        self.assertIs(persisted["passed"], False)
        self.assertEqual(persisted["reason"], "RULE_FAILED")
        self.assertEqual(persisted["basis"], "CURRENT_CAPTCHA_OBSERVATION")

    def test_uncertain_or_auth_barrier_does_not_clear_captcha_fact(self):
        for barrier in ("INTERVENTION", "AUTH"):
            with self.subTest(barrier=barrier):
                self._set(state="PREPARED", trace=["PREPARED"])
                with self.store.engine.begin() as c:
                    c.execute(m.audit.delete().where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action == "APPLICATION_CAPTCHA_OBSERVATION",
                    ))
                _stop_for_detected_barrier(
                    self.store, self.application_id, barrier,
                    current_state="PREPARED")
                with self.store.engine.connect() as c:
                    count = c.execute(select(func.count()).select_from(m.audit).where(
                        m.audit.c.entity_id == self.application_id,
                        m.audit.c.action == "APPLICATION_CAPTCHA_OBSERVATION",
                    )).scalar_one()
                self.assertEqual(count, 0)
                criterion = self._get()[1]["captcha"]
                self.assertIsNone(criterion["value"])
                self.assertIs(criterion["passed"], False)
                self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
                self.assertEqual(criterion["basis"], "NO_CAPTCHA_OBSERVATION")

    def test_stale_profile_captcha_barrier_stops_without_recording_stale_observation(self):
        self.store.save_profile({**PROFILE, "name": "Alex Changed"})
        before = self._application()
        completed = _stop_for_detected_barrier(
            self.store, self.application_id, "CAPTCHA",
            current_state=before["state"])
        self.assertEqual(completed["state"], "USER_INTERVENTION_REQUIRED")
        self.assertEqual(completed["trace"][-1], "CAPTCHA_REQUIRED")
        with self.store.engine.connect() as c:
            count = c.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_CAPTCHA_OBSERVATION",
            )).scalar_one()
        self.assertEqual(count, 0)
        criterion = self._get()[1]["captcha"]
        self.assertIs(criterion["value"], True)
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["basis"], "RECORDED_CAPTCHA_STOP")

    def test_unexpected_captcha_observation_error_propagates(self):
        before = self._application()
        with patch(
            "services.applications.mock_adapter.record_captcha_observation",
            side_effect=ValueError("UNEXPECTED_ERROR"),
        ):
            with self.assertRaisesRegex(ValueError, "UNEXPECTED_ERROR"):
                _stop_for_detected_barrier(
                    self.store, self.application_id, "CAPTCHA",
                    current_state=before["state"])

    def test_route_adapter_confidence_uses_derived_verified_score(self):
        self._set_route_provider("greenhouse")
        body, criteria = self._get()
        criterion = criteria["application_adapter_confidence"]
        self.assertEqual(criterion["value"], 80)
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FAILED")
        self.assertEqual(criterion["basis"], "ADAPTER_CONFIDENCE_VERIFIED")
        self.assertFalse(body["rule_passed"])

    def test_registered_adapter_without_record_stays_unknown(self):
        self._set_route_provider("workable")
        _, criteria = self._get()
        criterion = criteria["application_adapter_confidence"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"], "ADAPTER_CONFIDENCE_RECORD_UNKNOWN")

    def test_stale_and_partial_adapter_records_never_pass_threshold(self):
        self._set_route_provider("greenhouse")
        record = adapter_confidence.FIXTURE_CAPABILITY_RECORDS["greenhouse"]
        stale = replace(record, adapter_revision="0" * 64)
        with patch.object(adapter_confidence, "FIXTURE_CAPABILITY_RECORDS",
                          {"greenhouse": stale}):
            _, criteria = self._get()
        criterion = criteria["application_adapter_confidence"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"], "ADAPTER_CONFIDENCE_RECORD_STALE")

        fixture_tests = dict(record.fixture_tests)
        fixture_tests.pop("submission")
        partial = replace(record, fixture_tests=fixture_tests)
        with patch.object(adapter_confidence, "FIXTURE_CAPABILITY_RECORDS",
                          {"greenhouse": partial}):
            _, criteria = self._get()
        criterion = criteria["application_adapter_confidence"]
        self.assertEqual(criterion["value"], 79)
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FAILED")
        self.assertEqual(criterion["basis"], "ADAPTER_CONFIDENCE_RECORD_PARTIAL")

    def test_source_autosubmit_requires_row_and_both_global_gates(self):
        self._set_route_provider("greenhouse")
        _, criteria = self._get()
        criterion = criteria["source_autosubmit_enabled"]
        self.assertIs(criterion["value"], False)
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FAILED")
        self.assertEqual(criterion["basis"], "SOURCE_AUTOSUBMIT_NOT_AUTHORIZED")

        self._save_preferences(automation_switches={"auto_submit_enabled": True})
        _, criteria = self._get()
        self.assertIs(criteria["source_autosubmit_enabled"]["value"], False)
        self.assertEqual(criteria["source_autosubmit_enabled"]["basis"],
                         "SOURCE_AUTOSUBMIT_NOT_AUTHORIZED")

        with patch(
            "services.automation.source_submission_policy."
            "configured_submission_policy",
            return_value=Policy(external_submissions_enabled=True),
        ):
            body, criteria = self._get()
            criterion = criteria["source_autosubmit_enabled"]
            self.assertIs(criterion["value"], True)
            self.assertIs(criterion["passed"], True)
            self.assertIsNone(criterion["reason"])
            self.assertEqual(criterion["basis"], "SOURCE_AUTOSUBMIT_AUTHORIZED")
            # The other criteria still deny; adapter confidence is 80 < 96.
            self.assertFalse(body["rule_passed"])

            self._save_preferences(
                automation_switches={"auto_submit_enabled": False})
            _, criteria = self._get()
            self.assertIs(criteria["source_autosubmit_enabled"]["value"], False)
            self.assertEqual(criteria["source_autosubmit_enabled"]["basis"],
                             "SOURCE_AUTOSUBMIT_NOT_AUTHORIZED")

            self._save_preferences(
                automation_switches={"auto_submit_enabled": True},
                source_submission_policy={
                    "sources": {
                        "greenhouse": {"autofill": True, "autosubmit": False},
                    },
                    "unknown": {"autofill": True, "autosubmit": False},
                },
            )
            _, criteria = self._get()
            criterion = criteria["source_autosubmit_enabled"]
            self.assertIs(criterion["value"], False)
            self.assertEqual(criterion["reason"], "RULE_FAILED")
            self.assertEqual(criterion["basis"], "SOURCE_AUTOSUBMIT_DISABLED")

    def test_invalid_persisted_source_policy_stays_unknown(self):
        self._set_route_provider("greenhouse")
        application = self._application()
        key = identity(application["profile_id"], application["profile_version"])
        with self.store.engine.begin() as c:
            contact = dict(c.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.id == key)).scalar_one())
            preferences = dict(contact["preferences"])
            preferences["source_submission_policy"] = {
                "sources": {
                    "greenhouse": {"autofill": True, "autosubmit": True},
                },
                "unknown": {"autofill": True, "autosubmit": False},
                "unexpected": True,
            }
            contact["preferences"] = preferences
            c.execute(update(m.profile_versions).where(
                m.profile_versions.c.id == key).values(contact=contact))
        _, criteria = self._get()
        criterion = criteria["source_autosubmit_enabled"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"], "SOURCE_SUBMISSION_POLICY_INVALID")
        with self.store.engine.begin() as c:
            contact["preferences"] = ["malformed"]
            c.execute(update(m.profile_versions).where(
                m.profile_versions.c.id == key).values(contact=contact))
        _, criteria = self._get()
        criterion = criteria["source_autosubmit_enabled"]
        self.assertIsNone(criterion["value"])
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"],
                         "SOURCE_SUBMISSION_POLICY_UNAVAILABLE")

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
                     "sensitive_review_required", "source_autosubmit_enabled"):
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

    def _assert_duplicate(self):
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], True)
        self.assertIs(criteria["duplicate_application"]["passed"], False)
        self.assertEqual(criteria["duplicate_application"]["reason"], "RULE_FAILED")

    def _track(self, status, request_id):
        response = self.client.put(
            f"/profiles/fixture/applications/{self.application_id}/tracking/status",
            json={"status": status, "request_id": request_id})
        self.assertEqual(response.status_code, 200, response.text)

    def test_external_report_of_prepared_application_is_a_duplicate(self):
        application = self._application()
        route = self._row(m.routes, m.routes.c.id, application["route_id"])
        response = self.client.post("/applications/external", json={
            "profile_id": "fixture", "request_id": "external-1",
            "company": "Any Company", "title": "Any Title", "source": "MANUAL",
            "applied_at": "2026-12-01T10:00:00Z", "application_url": route["url"]})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["application_id"], self.application_id)
        self.assertEqual(self._application()["state"], "PREPARED")
        self._assert_duplicate()
        # The report itself remains evidence after the status is reset.
        self._track("SAVED", "reset")
        self._assert_duplicate()

    def test_each_applied_or_later_tracking_status_is_a_duplicate(self):
        for index, status in enumerate((
                "APPLIED", "RECRUITER_CONTACT", "INTERVIEW", "TECHNICAL_INTERVIEW",
                "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN")):
            with self.subTest(status=status):
                with self.store.engine.begin() as c:
                    c.execute(m.audit.delete().where(
                        m.audit.c.action == "APPLICATION_PIPELINE_STATUS"))
                self._track(status, f"status-{index}")
                self._assert_duplicate()
                self._track("SAVED", f"reset-{index}")
                self._assert_duplicate()

    def test_pre_application_tracking_statuses_are_not_duplicates(self):
        for status in ("SAVED", "READY", None):
            self._track(status, f"early-{status}")
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], False)

    def test_reported_resume_version_is_a_duplicate(self):
        with self.store.engine.begin() as c:
            c.execute(resume_outcome_bindings.insert().values(
                id=uuid4().hex, profile_id="fixture",
                application_id=self.application_id, document_id="resume",
                document_version=1, document_sha256="0" * 64, variant_id="variant",
                reported_at=now(), request_id="resume-1", created_at=now()))
        self._assert_duplicate()

    def test_externally_applied_job_stays_a_duplicate_after_restore(self):
        response = self.client.post("/applications/external", json={
            "profile_id": "fixture", "request_id": "external-restore",
            "company": "Restore Company", "title": "Restore Role", "source": "MANUAL",
            "applied_at": "2026-12-01T10:00:00Z",
            "application_url": "https://jobs.example/restore-role"})
        self.assertEqual(response.status_code, 201, response.text)
        backup = export_profile_backup(self.store, "fixture", output_dir=self.root)

        target_root = self.root / "restored"
        target_root.mkdir()
        target = Store(f"sqlite:///{(target_root / 'r.db').as_posix()}")
        target.migrate()
        self.addCleanup(target.engine.dispose)
        target.bind_workspace_mode("FIXTURE")
        with TestClient(create_app(target, ORIGIN, target_root,
                                   operation_mode="FIXTURE")) as client:
            preview = client.post("/profile-restores/preview", json={"backup": backup})
            self.assertEqual(preview.status_code, 200, preview.text)
            restored = client.post("/profile-restores", json={
                "backup": backup, "request_id": "restore-1",
                "expected_fingerprint": preview.json()["fingerprint"], "confirmed": True})
            self.assertEqual(restored.status_code, 201, restored.text)
            profile_id = restored.json()["profile_id"]
            row = next(item for item in target.applications(profile_id)
                       if item["target"] == "EXTERNAL_REPORTED")
            self.assertEqual((row["state"], row["submitted_at"]), ("REVIEW_REQUIRED", None))
            body = client.get(f"/profiles/{profile_id}/applications/{row['id']}"
                              "/auto-submit-rule").json()
        criterion = next(item for item in body["criteria"]
                         if item["id"] == "duplicate_application")
        self.assertIs(criterion["value"], True)
        self.assertIs(criterion["passed"], False)

    def _insert_sibling_application(
            self, *, state="PREPARED", target="MOCK", submitted_at=None,
            same_route_key=True, requisition_override=None, url_override=None):
        application = self._application()
        route = self._row(m.routes, m.routes.c.id, application["route_id"])
        job = self._row(m.jobs, m.jobs.c.id, application["job_id"])
        sibling_job_id = uuid4().hex
        sibling_route_id = uuid4().hex
        sibling_app_id = uuid4().hex
        requisition = (
            requisition_override if requisition_override is not None
            else route["requisition"] if same_route_key else f"other-{uuid4().hex[:8]}"
        )
        url = (
            url_override if url_override is not None
            else route["url"] if same_route_key
            else f"https://jobs.example/distinct-{uuid4().hex[:8]}"
        )
        with self.store.engine.begin() as c:
            c.execute(m.jobs.insert().values(
                **{**job, "id": sibling_job_id,
                   "requisition": requisition}))
            c.execute(m.routes.insert().values(
                **{**route, "id": sibling_route_id, "job_id": sibling_job_id,
                   "provider": "lever" if same_route_key else route["provider"],
                   "tenant": "other-tenant" if same_route_key else route["tenant"],
                   "requisition": requisition,
                   "url": url}))
            c.execute(m.applications.insert().values(
                **{**application, "id": sibling_app_id,
                   "job_id": sibling_job_id, "route_id": sibling_route_id,
                   "state": state, "target": target,
                   "submitted_at": submitted_at}))
        return sibling_app_id

    def test_route_alias_with_prior_submission_is_a_duplicate(self):
        self._insert_sibling_application(state="CONFIRMED", submitted_at=now())
        _, criteria = self._get()
        criterion = criteria["duplicate_application"]
        self.assertIs(criterion["value"], True)
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FAILED")
        self.assertEqual(criterion["basis"], "ROUTE_ALIAS_SUBMISSION_HISTORY")

    def test_route_alias_with_tracking_or_resume_outcome_is_a_duplicate(self):
        sibling_id = self._insert_sibling_application(state="PREPARED")
        with self.store.engine.begin() as c:
            c.execute(m.audit.insert().values(
                id=uuid4().hex,
                entity_id=identity("application-tracking", "fixture", sibling_id),
                action="APPLICATION_PIPELINE_STATUS",
                payload={"status": "APPLIED", "sequence": 1},
                timestamp=now()))
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], True)
        self.assertEqual(criteria["duplicate_application"]["basis"],
                         "ROUTE_ALIAS_SUBMISSION_HISTORY")

        with self.store.engine.begin() as c:
            c.execute(m.audit.delete().where(
                m.audit.c.entity_id == identity(
                    "application-tracking", "fixture", sibling_id)))
            c.execute(resume_outcome_bindings.insert().values(
                id=uuid4().hex, profile_id="fixture",
                application_id=sibling_id, document_id="resume",
                document_version=1, document_sha256="0" * 64,
                variant_id="variant", reported_at=now(),
                request_id="alias-resume-1", created_at=now()))
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], True)
        self.assertEqual(criteria["duplicate_application"]["basis"],
                         "ROUTE_ALIAS_SUBMISSION_HISTORY")

    def test_distinct_route_prior_submission_is_not_a_duplicate(self):
        self._insert_sibling_application(
            state="CONFIRMED", submitted_at=now(), same_route_key=False)
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], False)
        self.assertIs(criteria["duplicate_application"]["passed"], True)
        self.assertEqual(criteria["duplicate_application"]["basis"],
                         "APPLICATION_SUBMISSION_HISTORY")

    def test_malformed_tracking_event_fails_closed_as_duplicate(self):
        with self.store.engine.begin() as c:
            c.execute(m.audit.insert().values(
                id=uuid4().hex,
                entity_id=identity(
                    "application-tracking", "fixture", self.application_id),
                action="APPLICATION_PIPELINE_STATUS",
                payload={"status": "NOT_A_VALID_STATUS", "sequence": 1},
                timestamp=now()))
        _, criteria = self._get()
        self.assertIs(criteria["duplicate_application"]["value"], True)
        self.assertIs(criteria["duplicate_application"]["passed"], False)
        self.assertEqual(criteria["duplicate_application"]["reason"], "RULE_FAILED")

    def test_unresolvable_route_identity_fails_closed_as_unknown(self):
        with patch.object(
                auto_submit_facts, "route_underlying_key",
                side_effect=ValueError("APPLICATION_ROUTE_IDENTITY_UNAVAILABLE")):
            _, criteria = self._get()
        criterion = criteria["duplicate_application"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"], "ROUTE_IDENTITY_UNAVAILABLE")

    def test_duplicate_history_bound_exceeded_fails_closed_as_unknown(self):
        self._insert_sibling_application(state="PREPARED", same_route_key=False)
        with patch.object(auto_submit_facts, "_DUPLICATE_HISTORY_BOUND", 0):
            _, criteria = self._get()
        criterion = criteria["duplicate_application"]
        self.assertIsNone(criterion["value"])
        self.assertIs(criterion["passed"], False)
        self.assertEqual(criterion["reason"], "RULE_FACT_UNKNOWN")
        self.assertEqual(criterion["basis"], "DUPLICATE_HISTORY_BOUND_EXCEEDED")

    def test_other_profile_and_unknown_application_are_not_found(self):
        for path in (f"/profiles/other/applications/{self.application_id}",
                     "/profiles/fixture/applications/unknown"):
            response = self.client.get(path + "/auto-submit-rule")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["detail"]["code"], "APPLICATION_NOT_FOUND")

    def test_missing_route_marks_duplicate_application_unknown(self):
        from services.applications.auto_submit_facts import _already_applied
        application = self._application()
        with self.store.engine.connect() as c:
            value, basis = _already_applied(c, application, None)
        self.assertIsNone(value)
        self.assertEqual(basis, "ROUTE_NOT_FOUND")
        with self.store.engine.connect() as c:
            value, basis = _already_applied(c, application, {})
        self.assertIsNone(value)
        self.assertEqual(basis, "ROUTE_IDENTITY_UNAVAILABLE")

    def test_read_leaves_no_database_lock(self):
        # Two events: the first already proves a duplicate, one is left unread.
        self._track("APPLIED", "lock-applied")
        self._track("SAVED", "lock-reset")
        self._get()
        raw = sqlite3.connect(self.store.engine.url.database, timeout=0)
        self.addCleanup(raw.close)
        raw.execute("BEGIN EXCLUSIVE")
        raw.rollback()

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
