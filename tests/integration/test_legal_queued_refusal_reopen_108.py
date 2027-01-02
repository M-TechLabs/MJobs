"""MJ-REQ-107/#108: queued legal refusal and legacy compatibility survive reopen.

Synthetic SQLite and mock fixtures only.  The public profile and mock-run APIs
admit a run and withdraw a legal declaration before the Store is disposed and
reopened; the worker refuses before any adapter or browser starts.  Legacy
profile rows without a preferences mapping keep their pre-preference defaults.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.answer_resume import admit_resume, read_review
from services.applications.attempt_history import AttemptConflict
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
    questionnaire_fingerprint,
)
from services.applications.run_requests import (
    queue_mock_run,
    read_mock_run,
    validate_run_operation,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


PROFILE_ID = "fixture"
APPLICATION_ID = "synthetic-legal-queued-reopen-application"
ROUTE_ID = "synthetic-legal-queued-reopen-route"
QUESTION_ID = "legal-queued-reopen-question"
QUESTION = "Have you ever been convicted of a felony?"
MARKER = "SYNTHETIC_QUEUED_LEGAL_REOPEN_DO_NOT_ECHO"
LEGAL_PATH = "preferences.criminal_history_attestation"
LEGAL_ANSWER_ID = "synthetic-withdrawn-legal-answer-reopen"
LEGAL_FIELDS = (
    ("work_authorization", "SYNTHETIC_WORK_AUTHORIZATION_DO_NOT_ECHO", ""),
    ("sponsorship_needs", "NOT_REQUIRED", "NOT_SPECIFIED"),
    ("salary_expectations", "SYNTHETIC_SALARY_EXPECTATIONS_DO_NOT_ECHO", ""),
    ("criminal_history_attestation", "SYNTHETIC_CRIMINAL_HISTORY_DO_NOT_ECHO", ""),
    ("minimum_age_attestation", "SYNTHETIC_MINIMUM_AGE_DO_NOT_ECHO", ""),
    ("conflict_of_interest_disclosure", "SYNTHETIC_CONFLICT_OF_INTEREST_DO_NOT_ECHO", ""),
    ("legal_certifications", "SYNTHETIC_LEGAL_CERTIFICATIONS_DO_NOT_ECHO", ""),
    ("non_compete_obligations", "SYNTHETIC_NON_COMPETE_DO_NOT_ECHO", ""),
)
LABELS = {
    "country": "Country",
    "remote": "Remote role",
    "fixture_question": "Approved fixture answer",
}


def legal_questionnaire():
    return {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "B",
        "revision": 1,
        "questions": [{
            "id": QUESTION_ID,
            "label": QUESTION,
            "required": True,
            "requirements": {"profile_paths": [LEGAL_PATH]},
        }],
    }


def legal_answer_questionnaire():
    return {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "B",
        "revision": 1,
        "questions": [{
            "id": QUESTION_ID,
            "label": QUESTION,
            "required": True,
            "requirements": {"answer_ids": [LEGAL_ANSWER_ID]},
        }],
    }


def profile_payload(profile):
    payload = {
        key: profile[key]
        for key in ("id", "name", "email", "contact", "preferences")
    }
    payload["facts"] = [{
        "id": row.get("fact_id", row["id"]),
        "kind": row["kind"],
        "text": row["text"],
        "source": row["source"],
        "confidence": row["confidence"],
        "verified": row["verified"],
        "user_approved": row["user_approved"],
    } for row in profile["facts"]]
    payload["answers"] = profile["answers"]
    payload["expected_version"] = profile["version"]
    return payload


class LegalQueuedDeclarationReopenTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-queued-reopen-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'queued.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.fixture_context = fixture_server(close_connections=True)
        self.origin = self.fixture_context.__enter__()
        self.addCleanup(lambda: self.fixture_context.__exit__(None, None, None))
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = LABELS[row["id"]]
        profile["preferences"] = {
            **profile.get("preferences", {}),
            "criminal_history_attestation": MARKER,
        }
        self.store.save_profile(profile)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        self.application_id = prepare(
            self.store, job["id"], "fixture", self.root,
        )
        record_mock_slot_reviews(
            self.store, self.application_id, self.origin,
            questionnaire=legal_questionnaire(),
        )
        application = self.store.application(self.application_id)
        self.pinned_profile = self.store.profile(
            application["profile_id"], application["profile_version"],
        )
        self.assertEqual(
            self.pinned_profile["preferences"]["criminal_history_attestation"],
            MARKER,
        )

    def test_public_profile_and_mock_run_api_refuse_after_store_reopen(self):
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one())
        baseline = build_preflight_result(
            self.pinned_profile,
            route,
            legal_questionnaire(),
            {"resume", "cover-letter"},
            application_id=self.application_id,
        )
        self.assertEqual(baseline["result"], "PASS", baseline)
        self.assertEqual(
            baseline["mappings"][0]["profile_paths"], [LEGAL_PATH],
        )
        self.assertNotIn(MARKER, str(baseline))

        app = create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )
        endpoint = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run"
        )
        request_id = "legal-queued-reopen-api"
        with TestClient(app) as client:
            queued = client.post(endpoint, json={
                "submit": False,
                "request_id": request_id,
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            queued_body = queued.json()
            self.assertEqual(queued_body["state"], "QUEUED")
            self.assertNotIn(MARKER, str(queued_body))
            operation_id = queued_body["operation_id"]

            profile = client.get("/profiles/fixture").json()
            self.assertEqual(
                profile["preferences"]["criminal_history_attestation"], MARKER,
            )
            withdrawn = deepcopy(profile)
            withdrawn["preferences"]["criminal_history_attestation"] = "   "
            put = client.put("/profiles", json=profile_payload(withdrawn))
            self.assertEqual(put.status_code, 200, put.text)
            after = client.get("/profiles/fixture")
            self.assertEqual(after.status_code, 200, after.text)
            after_body = after.json()
            self.assertNotEqual(after_body["version"], profile["version"])
            self.assertEqual(
                after_body["preferences"]["criminal_history_attestation"], "",
            )
            self.assertNotIn(MARKER, after.text)

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            before_application = reopened.application(self.application_id)
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": self.origin,
                "MJOBS_OUTPUT_DIR": str(self.root),
            }), patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("adapter must not start"),
            ) as adapter, patch(
                "services.applications.mock_adapter.sync_playwright",
                side_effect=AssertionError("browser must not start"),
            ) as browser:
                result = execute_operation(operation_id)
            adapter.assert_not_called()
            browser.assert_not_called()
            self.assertEqual(result["status"], "BLOCKED", result)
            with reopened.engine.connect() as connection:
                operation = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id,
                )).mappings().one())
                audit_payloads = [row["payload"] for row in connection.execute(
                    select(m.audit),
                ).mappings()]
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(operation["error"], "APPLICATION_RUN_INPUT_CHANGED")
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            self.assertEqual(
                reopened.application(self.application_id), before_application,
            )
            self.assertNotIn(
                MARKER,
                str([operation, audit_payloads, result,
                     reopened.profile("fixture")]),
            )
            with TestClient(create_app(
                reopened, self.origin, self.root, operation_mode="FIXTURE",
            )) as client:
                read = client.get(
                    f"/profiles/fixture/applications/{self.application_id}"
                    f"/mock-runs/{request_id}",
                )
                self.assertEqual(read.status_code, 200, read.text)
                receipt = read.json()
                self.assertEqual(receipt["state"], "BLOCKED")
                self.assertEqual(
                    receipt["error_code"], "APPLICATION_RUN_INPUT_CHANGED",
                )
                self.assertFalse(receipt["external_submission_enabled"])
                self.assertNotIn(MARKER, read.text)
        finally:
            reopened.engine.dispose()


class LegalQueuedResumeReopenTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-resume-reopen-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'resume.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.fixture_context = fixture_server(close_connections=True)
        self.origin = self.fixture_context.__enter__()
        self.addCleanup(lambda: self.fixture_context.__exit__(None, None, None))
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = LABELS[row["id"]]
        profile["answers"].append({
            "id": LEGAL_ANSWER_ID,
            "question": QUESTION,
            "text": MARKER,
            "source": "Synthetic unit fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        })
        self.store.save_profile(profile)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        self.application_id = prepare(
            self.store, job["id"], "fixture", self.root,
        )

    def test_queued_resume_answer_withdrawal_refuses_worker_after_store_reopen(self):
        application = self.store.application(self.application_id)
        persist_preflight(self.store, self.application_id, {
            "result": "UNKNOWN",
            "reason": "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            "observed_at": "2026-12-27T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "B",
            "metadata_fingerprint": questionnaire_fingerprint(
                legal_answer_questionnaire(),
            ),
            "mappings": [],
            "missing": [{"question_id": QUESTION_ID, "question": QUESTION}],
        })
        review = read_review(
            self.store, PROFILE_ID, self.application_id, QUESTION_ID,
        )
        self.assertEqual(review["profile_version"], application["profile_version"])
        self.assertIn(
            LEGAL_ANSWER_ID, {row["id"] for row in review["answer_bank"]},
        )
        request_id = "legal-answer-reopen-queued"
        queued = admit_resume(self.store, PROFILE_ID, self.application_id, {
            "request_id": request_id,
            "question_id": QUESTION_ID,
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"],
            "answer_id": LEGAL_ANSWER_ID,
            "expected_profile_version": review["profile_version"],
        })
        self.assertEqual(queued["state"], "QUEUED")
        self.assertNotIn(MARKER, str(queued))

        current = self.store.profile(PROFILE_ID)
        withdrawn = deepcopy(current)
        withdrawn["answers"] = [
            row for row in current["answers"] if row["id"] != LEGAL_ANSWER_ID
        ]
        self.store.save_profile(withdrawn)
        after = self.store.profile(PROFILE_ID)
        self.assertNotEqual(after["version"], current["version"])
        self.assertNotIn(LEGAL_ANSWER_ID, {row["id"] for row in after["answers"]})
        self.assertNotIn(MARKER, str(after))

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            before_application = reopened.application(self.application_id)
            with patch.dict(os.environ, {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": reopened.url,
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": self.origin,
                "MJOBS_OUTPUT_DIR": str(self.root),
            }), patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("adapter must not start"),
            ) as adapter, patch(
                "services.applications.mock_adapter.sync_playwright",
                side_effect=AssertionError("browser must not start"),
            ) as browser:
                result = execute_operation(queued["operation_id"])
            adapter.assert_not_called()
            browser.assert_not_called()
            self.assertEqual(result["status"], "BLOCKED", result)
            with reopened.engine.connect() as connection:
                operation = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == queued["operation_id"],
                )).mappings().one())
                audit_payloads = [row["payload"] for row in connection.execute(
                    select(m.audit),
                ).mappings()]
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(operation["error"], "APPLICATION_ANSWER_REVIEW_STALE")
            self.assertEqual(reopened.count("worker_operations"), 1)
            self.assertEqual(reopened.count("application_attempts"), 0)
            self.assertEqual(
                reopened.application(self.application_id), before_application,
            )
            self.assertFalse(
                latest_preflight(reopened, self.application_id)["is_current"],
            )
            receipt = read_mock_run(
                reopened, PROFILE_ID, self.application_id, request_id,
            )
            self.assertEqual(receipt["state"], "BLOCKED")
            self.assertEqual(
                receipt["error_code"], "APPLICATION_ANSWER_REVIEW_STALE",
            )
            self.assertNotIn(
                MARKER,
                str([operation, audit_payloads, result, receipt]),
            )
        finally:
            reopened.engine.dispose()


class LegalLegacyPreferenceReopenCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-legacy-reopen-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'legacy.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        self.app_id = prepare(
            self.store, self.store.jobs("fixture")[0]["id"], "fixture", self.root,
        )

    def queue(self, request="reviewed-run-1"):
        return queue_mock_run(
            self.store, PROFILE_ID, self.app_id, submit=False, request_id=request,
        )

    def operation(self, store, identifier):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier,
            )).mappings().one())

    def test_legacy_profile_without_preferences_survives_nonlegal_edit_and_store_reopen(self):
        application = self.store.application(self.app_id)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == PROFILE_ID,
                m.profile_versions.c.version == application["profile_version"],
            )).scalar_one()
            legacy = dict(row)
            legacy.pop("preferences")
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.profile_id == PROFILE_ID,
                m.profile_versions.c.version == application["profile_version"],
            ).values(contact=legacy))
        first = self.queue("legacy-reopen-replay")
        current = self.store.profile(PROFILE_ID)
        current["name"] = "Synthetic changed name"
        self.store.save_profile(current)
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            validate_run_operation(
                reopened, self.operation(reopened, first["operation_id"]),
            )
            replay = queue_mock_run(
                reopened, PROFILE_ID, self.app_id, submit=False,
                request_id="legacy-reopen-replay",
            )
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["operation_id"], first["operation_id"])
            self.assertEqual(reopened.count("worker_operations"), 1)
        finally:
            reopened.engine.dispose()

    def test_malformed_legacy_preferences_refuse_queued_run_after_store_reopen(self):
        first = self.queue("malformed-legacy-reopen")
        current = self.store.profile(PROFILE_ID)
        current["name"] = "Synthetic changed name"
        self.store.save_profile(current)
        application = self.store.application(self.app_id)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == PROFILE_ID,
                m.profile_versions.c.version == application["profile_version"],
            )).scalar_one()
            malformed = dict(row)
            malformed["preferences"] = None
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.profile_id == PROFILE_ID,
                m.profile_versions.c.version == application["profile_version"],
            ).values(contact=malformed))
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            with self.assertRaisesRegex(
                AttemptConflict, "APPLICATION_RUN_INPUT_CHANGED",
            ):
                validate_run_operation(
                    reopened, self.operation(reopened, first["operation_id"]),
                )
            self.assertEqual(reopened.count("application_attempts"), 0)
        finally:
            reopened.engine.dispose()

    def test_nonlegal_profile_edit_keeps_queued_run_compatible_after_store_reopen(self):
        current = self.store.profile(PROFILE_ID)
        updated = deepcopy(current)
        updated["preferences"]["criminal_history_attestation"] = (
            "SYNTHETIC_EXPLICIT_DECLARATION_DO_NOT_ECHO"
        )
        self.store.save_profile(updated)
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        app_id = prepare(self.store, job["id"], PROFILE_ID, self.root)
        self.assertEqual(
            self.store.application(app_id)["profile_version"],
            self.store.profile(PROFILE_ID)["version"],
        )
        queued = queue_mock_run(
            self.store, PROFILE_ID, app_id, submit=False,
            request_id="explicit-nonlegal-reopen",
        )
        current = self.store.profile(PROFILE_ID)
        current["name"] = "Synthetic nonlegal edit"
        self.store.save_profile(current)
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            validate_run_operation(
                reopened, self.operation(reopened, queued["operation_id"]),
            )
            self.assertEqual(reopened.count("worker_operations"), 1)
        finally:
            reopened.engine.dispose()


class LegalQueuedFieldWithdrawalReopenTests(unittest.TestCase):
    def test_all_explicit_fields_refuse_queued_run_after_store_reopen(self):
        for field, explicit, withdrawn in LEGAL_FIELDS:
            with self.subTest(field=field):
                with tempfile.TemporaryDirectory(
                    prefix=f"mjobs-legal-field-reopen-{field}-",
                ) as directory:
                    root = Path(directory)
                    store = Store(
                        f"sqlite:///{(root / 'field.db').as_posix()}",
                    )
                    store.migrate()
                    try:
                        store.bind_workspace_mode("FIXTURE")
                        store.save_profile({
                            "id": PROFILE_ID,
                            "name": "Alex Fixture",
                            "email": "alex@example.test",
                            "answers": [],
                            "facts": [],
                            "preferences": {field: explicit},
                        })
                        before = store.profile(PROFILE_ID)
                        with store.engine.begin() as connection:
                            upsert(connection, m.companies, {
                                "id": "company-fixture",
                                "name": "Fictional employer",
                                "domain": "fictional.example",
                            })
                            upsert(connection, m.jobs, {
                                "id": "job-fixture",
                                "company_id": "company-fixture",
                                "requisition": "job-fixture",
                                "title": "Systems Administrator",
                                "description": "Synthetic unit-test fixture.",
                                "skills": [],
                                "location": "Remote",
                                "remote_type": "REMOTE",
                                "attributes": {},
                            })
                            upsert(connection, m.routes, {
                                "id": ROUTE_ID,
                                "job_id": "job-fixture",
                                "company_id": "company-fixture",
                                "provider": "mock-ats",
                                "tenant": "example",
                                "requisition": "B",
                                "url": "http://127.0.0.1:1/ats/apply/B",
                            })
                            upsert(connection, m.applications, {
                                "id": APPLICATION_ID,
                                "job_id": "job-fixture",
                                "route_id": ROUTE_ID,
                                "profile_id": PROFILE_ID,
                                "profile_version": before["version"],
                                "state": "PREPARED",
                                "target": "MOCK",
                                "fact_ids": [],
                                "trace": {},
                                "document_version": 1,
                                "confirmation": None,
                                "created_at": "2026-12-27T00:00:00+00:00",
                                "submitted_at": None,
                            })
                        queued = queue_mock_run(
                            store, PROFILE_ID, APPLICATION_ID, submit=False,
                            request_id=f"queued-{field}",
                        )
                        self.assertEqual(queued["state"], "QUEUED")
                        current = store.profile(PROFILE_ID)
                        current["preferences"][field] = withdrawn
                        store.save_profile(current)
                        after = store.profile(PROFILE_ID)
                        self.assertNotEqual(after["version"], before["version"])
                        self.assertEqual(after["preferences"][field], withdrawn)
                        self.assertNotIn(explicit, str(after))
                        store.engine.dispose()
                        reopened = Store(store.url)
                        try:
                            with reopened.engine.connect() as connection:
                                operation = dict(connection.execute(
                                    select(m.operations).where(
                                        m.operations.c.id == queued["operation_id"],
                                    )
                                ).mappings().one())
                                audit_payloads = [row["payload"] for row in
                                                  connection.execute(select(m.audit)
                                                                     ).mappings()]
                            with self.assertRaises(AttemptConflict) as error:
                                validate_run_operation(reopened, operation)
                            self.assertEqual(
                                error.exception.code,
                                "APPLICATION_RUN_INPUT_CHANGED",
                            )
                            self.assertEqual(
                                reopened.count("worker_operations"), 1,
                            )
                            self.assertEqual(
                                reopened.count("application_attempts"), 0,
                            )
                            self.assertNotIn(
                                explicit,
                                json.dumps([operation, audit_payloads],
                                           default=str),
                            )
                        finally:
                            reopened.engine.dispose()
                    finally:
                        store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
