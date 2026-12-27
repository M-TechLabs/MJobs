"""MJ-REQ-107/#108: legal input withdrawn after an operation is queued stays closed.

The isolated synthetic fixture queues a normal local mock application operation,
withdraws the explicit legal declaration into a new profile version, and runs the
worker before any browser or dry-run execution is authorized.
"""
from copy import deepcopy
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import controlled_dry_run as controlled_service
from services.applications.answer_resume import admit_resume, read_review
from services.applications.attempt_history import AttemptConflict
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
    questionnaire_fingerprint,
)
from services.applications.run_requests import queue_mock_run, validate_run_operation
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import (
    verify_discovered_jobs,
    verify_job_company,
)
from workers.tasks import execute_operation


QUESTION_ID = "legal-withdrawal-question"
QUESTION = "Have you ever been convicted of a felony?"
MARKER = "SYNTHETIC_LEGAL_DECLARATION_DO_NOT_ECHO"
LEGAL_PATH = "preferences.criminal_history_attestation"
LEGAL_ANSWER_ID = "synthetic-withdrawn-legal-answer"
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


class LegalWithdrawalAfterQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-queued-withdrawal-",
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
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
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

    def execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def route(self):
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one())

    def operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def withdraw_legal_declaration(self):
        current = self.store.profile("fixture")
        withdrawn = deepcopy(current)
        withdrawn["preferences"]["criminal_history_attestation"] = "   "
        self.store.save_profile(withdrawn)
        after = self.store.profile("fixture")
        self.assertNotEqual(after["version"], current["version"])
        self.assertEqual(after["preferences"]["criminal_history_attestation"], "")
        self.assertNotIn(MARKER, str(after))
        return after

    def run_queued_legal_withdrawal(self, *, submit, request_id):
        queued = queue_mock_run(
            self.store, "fixture", self.application_id, submit=submit,
            request_id=request_id,
        )
        self.assertEqual(queued["state"], "QUEUED")
        baseline = build_preflight_result(
            self.pinned_profile,
            self.route(),
            legal_questionnaire(),
            {"resume", "cover-letter"},
            application_id=self.application_id,
        )
        self.assertEqual(baseline["result"], "PASS", baseline)
        self.assertEqual(baseline["mappings"][0]["profile_paths"], [LEGAL_PATH])
        self.assertNotIn(MARKER, str(baseline))

        self.withdraw_legal_declaration()
        before_application = self.store.application(self.application_id)
        with patch("workers.tasks.apply_mock",
                   side_effect=AssertionError("adapter must not start")) as adapter, \
             patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("browser must not start")) as browser:
            result = self.execute(queued["operation_id"])
        adapter.assert_not_called()
        browser.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        operation = self.operation(queued["operation_id"])
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["error"], "APPLICATION_RUN_INPUT_CHANGED")
        self.assertEqual(self.store.count("worker_operations"), 1)
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertEqual(self.store.application(self.application_id), before_application)
        with self.store.engine.connect() as connection:
            self.assertNotIn(
                MARKER,
                str([row["payload"] for row in connection.execute(
                    select(m.audit),
                ).mappings()]),
            )
        return operation

    def test_withdrawn_legal_declaration_after_queue_blocks_worker_dry_run(self):
        operation = self.run_queued_legal_withdrawal(
            submit=False, request_id="legal-withdrawal-queued-dry-run",
        )
        self.assertNotIn(MARKER, str(operation))

    def test_withdrawn_legal_declaration_after_queue_blocks_worker_mock_run(self):
        operation = self.run_queued_legal_withdrawal(
            submit=True, request_id="legal-withdrawal-queued-mock-run",
        )
        self.assertNotIn(MARKER, str(operation))


class LegalAnswerWithdrawalAfterQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-answer-queued-withdrawal-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'answer-queued.db').as_posix()}")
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
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)

    def execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def test_withdrawn_saved_legal_answer_after_resume_queue_blocks_worker(self):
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
            self.store, "fixture", self.application_id, QUESTION_ID,
        )
        self.assertEqual(review["profile_version"], application["profile_version"])
        self.assertIn(
            LEGAL_ANSWER_ID, {row["id"] for row in review["answer_bank"]},
        )
        queued = admit_resume(self.store, "fixture", self.application_id, {
            "request_id": "withdrawn-legal-answer-queued",
            "question_id": QUESTION_ID,
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"],
            "answer_id": LEGAL_ANSWER_ID,
            "expected_profile_version": review["profile_version"],
        })
        self.assertEqual(queued["state"], "QUEUED")
        self.assertNotIn(MARKER, str(queued))

        current = self.store.profile("fixture")
        withdrawn = deepcopy(current)
        withdrawn["answers"] = [
            row for row in current["answers"] if row["id"] != LEGAL_ANSWER_ID
        ]
        self.store.save_profile(withdrawn)
        after = self.store.profile("fixture")
        self.assertNotEqual(after["version"], current["version"])
        self.assertNotIn(LEGAL_ANSWER_ID, {row["id"] for row in after["answers"]})
        self.assertNotIn(MARKER, str(after))

        before_application = self.store.application(self.application_id)
        with patch("workers.tasks.apply_mock",
                   side_effect=AssertionError("adapter must not start")) as adapter, \
             patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("browser must not start")) as browser:
            result = self.execute(queued["operation_id"])
        adapter.assert_not_called()
        browser.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        with self.store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == queued["operation_id"],
            )).mappings().one())
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["error"], "APPLICATION_ANSWER_REVIEW_STALE")
        self.assertEqual(self.store.count("worker_operations"), 1)
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertEqual(self.store.application(self.application_id), before_application)
        self.assertFalse(latest_preflight(self.store, self.application_id)["is_current"])
        with self.store.engine.connect() as connection:
            audit_payloads = [row["payload"] for row in connection.execute(
                select(m.audit),
            ).mappings()]
        self.assertNotIn(MARKER, str(audit_payloads))


class LegalWithdrawalControlledDryRunTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-controlled-dry-run-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'dry-run.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.addCleanup(self.store.engine.dispose)
        profile = deepcopy(PROFILE)
        profile["preferences"] = {
            **profile.get("preferences", {}),
            "criminal_history_attestation": MARKER,
        }
        profile["answers"].append({
            "id": "weekends",
            "question": "Can you work weekends?",
            "text": "Yes, weekends are available.",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        })
        self.store.save_profile(profile)
        with fixture_server(close_connections=True) as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture")
                       if row["requisition"] == "B")
            verify_job_company(self.store, job)
            self.application_id = prepare(
                self.store, job["id"], "fixture", self.root,
            )
        application = self.store.application(self.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="greenhouse",
                tenant="example",
                requisition="12345",
                url="https://boards.greenhouse.io/example/jobs/12345",
            ))
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def dry_run_path(self):
        return (
            f"/profiles/fixture/applications/{self.application_id}"
            "/controlled-dry-run"
        )

    def review_and_queue(self):
        preview = self.client.get(self.dry_run_path())
        self.assertEqual(preview.status_code, 200, preview.text)
        preview = preview.json()
        self.assertTrue(preview["ready"], preview)
        self.assertNotIn(MARKER, str(preview))
        reviewed = self.client.post(self.dry_run_path() + "/reviews", json={
            "request_id": "legal-withdrawal-review",
            "fingerprint": preview["fingerprint"],
            "acknowledged": True,
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        body = {
            "request_id": "legal-withdrawal-dry-run",
            "fingerprint": preview["fingerprint"],
        }
        queued = self.client.post(self.dry_run_path() + "/runs", json=body)
        self.assertEqual(queued.status_code, 202, queued.text)
        return body, queued.json()

    def execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def test_withdrawn_legal_declaration_after_dry_run_queue_blocks_before_browser(self):
        body, queued = self.review_and_queue()
        current = self.store.profile("fixture")
        withdrawn = deepcopy(current)
        withdrawn["preferences"]["criminal_history_attestation"] = "   "
        self.store.save_profile(withdrawn, expected_version=current["version"])
        after = self.store.profile("fixture")
        self.assertNotEqual(after["version"], current["version"])
        self.assertEqual(after["preferences"]["criminal_history_attestation"], "")
        with patch.object(
            controlled_service, "run_browser",
            side_effect=AssertionError("browser must not start"),
        ) as browser:
            result = self.execute(queued["operation_id"])
        browser.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        read = self.client.get(
            self.dry_run_path() + "/runs/" + body["request_id"],
        ).json()
        self.assertEqual(read["state"], "BLOCKED")
        self.assertEqual(read["error_code"], "CONTROLLED_DRY_RUN_STALE")
        self.assertIsNone(read["receipt"])
        self.assertNotIn(MARKER, str(read))
        self.assertEqual(self.store.count("application_attempts"), 0)


class LegalLegacyPreferenceCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-legacy-preferences-",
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

    def queue(self, request="reviewed-run-1", submit=False):
        return queue_mock_run(
            self.store, "fixture", self.app_id, submit=submit, request_id=request,
        )

    def operation(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier,
            )).mappings().one())

    def test_legacy_profile_without_preferences_survives_nonlegal_edit_and_replay(self):
        application = self.store.application(self.app_id)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == "fixture",
                m.profile_versions.c.version == application["profile_version"],
            )).scalar_one()
            legacy = dict(row)
            legacy.pop("preferences")
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.profile_id == "fixture",
                m.profile_versions.c.version == application["profile_version"],
            ).values(contact=legacy))
        first = self.queue("legacy-replay")
        current = self.store.profile("fixture")
        current["name"] = "Synthetic changed name"
        self.store.save_profile(current)
        validate_run_operation(self.store, self.operation(first["operation_id"]))
        replay = self.queue("legacy-replay")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["operation_id"], first["operation_id"])
        self.assertEqual(self.store.count("worker_operations"), 1)

    def test_malformed_legacy_preferences_refuse_queued_run(self):
        first = self.queue("malformed-legacy")
        current = self.store.profile("fixture")
        current["name"] = "Synthetic changed name"
        self.store.save_profile(current)
        application = self.store.application(self.app_id)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == "fixture",
                m.profile_versions.c.version == application["profile_version"],
            )).scalar_one()
            malformed = dict(row)
            malformed["preferences"] = None
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.profile_id == "fixture",
                m.profile_versions.c.version == application["profile_version"],
            ).values(contact=malformed))
        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_RUN_INPUT_CHANGED"):
            validate_run_operation(self.store, self.operation(first["operation_id"]))


if __name__ == "__main__":
    unittest.main()
