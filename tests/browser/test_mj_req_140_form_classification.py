"""Dedicated ordinary mock fixture oracle for MJ-REQ-140 structural receipts."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import func, select, update

from fixtures.mock_server import fixture_server
from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.attempt_history import FINISHED, STARTED, _event_id
from services.applications.form_classification_receipts import ACTION
from services.applications.submission_admission import authorize_submission
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class MJReq140FormClassificationBrowserTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database = self.root / "classification.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.addCleanup(self.store.engine.dispose)

    def prepared(self, origin):
        discover(self.store, origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs()
                   if row["requisition"] == "B")
        application_id = prepare(self.store, job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, application_id, origin)
        return application_id

    def receipt_rows(self, application_id, store=None):
        store = store or self.store
        with store.engine.connect() as connection:
            return list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == ACTION)).scalars())

    def test_mock_submission_writes_one_replay_safe_value_free_two_stage_pass(self):
        with fixture_server() as origin:
            application_id = self.prepared(origin)
            # submit=True is explicit consent for this synthetic loopback fixture.
            result = mock_adapter.apply_mock(
                self.store, application_id, origin, self.root, submit=True)
            self.assertEqual(result["state"], "CONFIRMED")
            rows = self.receipt_rows(application_id)
            self.assertEqual(len(rows), 1)
            receipt = rows[0]
            self.assertEqual(receipt["result"], "PASS")
            self.assertEqual(receipt["application_id"], application_id)
            with self.store.engine.connect() as connection:
                started_attempt = connection.execute(select(m.attempts.c.id).where(
                    m.attempts.c.application_id == application_id)).scalar_one()
            self.assertEqual(receipt["attempt_id"], started_attempt)
            self.assertEqual(set(receipt), {
                "schema_version", "application_id", "attempt_id", "route_id",
                "profile_version", "document_version", "input_sha256",
                "questionnaire_sha256", "result",
            })
            self.store.engine.dispose()
            reopened = Store(f"sqlite:///{self.database.as_posix()}")
            try:
                self.assertEqual(self.receipt_rows(application_id, reopened), rows)
            finally:
                reopened.engine.dispose()

    def test_rendered_workflow_category_mismatch_writes_no_pass_receipt(self):
        with fixture_server() as origin:
            application_id = self.prepared(origin)
            original = mock_adapter._visible_form_controls
            calls = 0

            def mutate_rendered_supporting_control(page):
                nonlocal calls
                calls += 1
                # The normal flow calls this for initial/dynamic inspection,
                # then immediately before Review. Change only the optional
                # supporting input's structural multiplicity after upload.
                if calls == 3:
                    page.locator('input[name="supporting"]').evaluate(
                        "control => { control.multiple = false; }")
                return original(page)

            with patch.object(mock_adapter, "_visible_form_controls",
                              side_effect=mutate_rendered_supporting_control):
                result = mock_adapter.apply_mock(
                    self.store, application_id, origin, self.root, submit=True)

            self.assertEqual(calls, 4)
            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            self.assertEqual(self.receipt_rows(application_id), [])
            with self.store.engine.connect() as connection:
                attempts = list(connection.execute(select(m.attempts).where(
                    m.attempts.c.application_id == application_id)).mappings())
                submitting = list(connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "SUBMITTING",
                )).scalars())
                self.assertEqual(len(attempts), 1)
                attempt = attempts[0]
                started = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.id == _event_id(STARTED, attempt["id"]),
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == STARTED,
                )).scalar_one()
                finished = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.id == _event_id(FINISHED, attempt["id"]),
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == FINISHED,
                )).scalar_one()
            self.assertEqual(submitting, [])
            self.assertEqual(attempt["state"], "REVIEW_REQUIRED")
            self.assertEqual(attempt["steps"][-1], "VALIDATE:COMPLETED")
            self.assertFalse(any(step.split(":", 1)[0] in {"SUBMIT", "VERIFY_CONFIRMATION"}
                                 for step in attempt["steps"]))
            self.assertEqual(started["attempt_id"], attempt["id"])
            self.assertEqual(started["snapshot"]["route_id"], result["route_id"])
            self.assertEqual(finished["attempt_id"], attempt["id"])
            self.assertEqual(finished["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(
                origin + "/_test/request-counts", trust_env=False, timeout=5,
            ).json()["submit"], 0)

    def test_direct_mock_admission_without_current_attempt_is_read_only_refusal(self):
        with fixture_server() as origin:
            application_id = self.prepared(origin)
            self.store.transition(application_id, ["PREPARED"], "FILLING")
            self.store.transition(application_id, ["FILLING"], "READY_TO_SUBMIT")
            application = self.store.application(application_id)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.matches).where(
                    m.matches.c.job_id == application["job_id"],
                    m.matches.c.profile_id == application["profile_id"],
                    m.matches.c.profile_version == application["profile_version"],
                ).values(score=100))

            def durable_state():
                with self.store.engine.connect() as connection:
                    return (
                        dict(connection.execute(select(m.applications).where(
                            m.applications.c.id == application_id,
                        )).mappings().one()),
                        connection.execute(select(func.count()).select_from(
                            m.attempts).where(
                                m.attempts.c.application_id == application_id,
                            )).scalar_one(),
                        connection.execute(select(func.count()).select_from(
                            m.audit).where(
                                m.audit.c.entity_id == application_id,
                            )).scalar_one(),
                    )

            before = durable_state()
            decision = authorize_submission(
                self.store, application_id, confidence=100,
                policy=Policy(minimum_match=0, minimum_confidence=0,
                              hourly_limit=100, daily_limit=100,
                              company_limit=100,
                              max_application_routes_per_canonical_job=100),
            )
            after = durable_state()
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reasons,
                             ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
            self.assertEqual(before, after)
            self.assertEqual(after[0]["state"], "READY_TO_SUBMIT")
            self.assertEqual(after[1], 0)


if __name__ == "__main__":
    unittest.main()
