"""Company-wide pause across application checkpoints preserves queued work (MJ-REQ-153)."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import controlled_dry_run as dry_run_service
from services.discovery.pause import (
    COMPANY_PAUSED_CODE,
    company_pause_state,
    pause_company,
    resume_company,
)
from tests.integration import test_controlled_application_dry_run as dry_run_baseline
from tests.integration import test_application_form_review_flow as form_review_baseline
from tests.integration import test_application_pipeline as pipeline_baseline
from workers.tasks import execute_operation


def _application_company_id(store, application_id):
    with store.engine.begin() as connection:
        company_id = connection.execute(
            select(m.jobs.c.company_id)
            .join(m.applications, m.applications.c.job_id == m.jobs.c.id)
            .where(m.applications.c.id == application_id)
        ).scalar_one()
        if connection.execute(
            select(m.companies.c.id).where(m.companies.c.id == company_id)
        ).scalar_one_or_none() is None:
            connection.execute(m.companies.insert().values(
                id=company_id, name="Synthetic Pause Company", domain="",
            ))
    return company_id


class CompanyPauseApplicationFormReview154Tests(unittest.TestCase):
    def _new_case(self):
        case = form_review_baseline.ApplicationFormReviewFlowTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        return case

    def _queue_review(self, case, request_id):
        path = f"/profiles/fixture/applications/{case.application_id}/form-reviews"
        queued = case.client.post(path, json={"request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        return path, queued.json()["operation_id"]

    def _execute_review(self, case, operation_id, client_factory):
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": case.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(case.root),
        }), patch("workers.tasks.PublicCompanyClient", client_factory):
            return execute_operation(operation_id)

    def _review_client(self, expected_url, *, on_get=None):
        class FakeResponse:
            headers = {"content-type": "text/html; charset=utf-8"}
            content = b"<form><input id='review_field' name='review_field' type='text'></form>"

            def __init__(self, url):
                self.url = url

        class FakePublicClient:
            gets = 0

            def __init__(self, website, check=None, total_timeout=None):
                self.website = website
                self.check = check

            def get(self, url):
                type(self).gets += 1
                self.check()
                if url != expected_url or not self.allowed(url):
                    raise AssertionError("Worker requested a different URL")
                if on_get is not None:
                    on_get(url)
                return FakeResponse(url)

            def allowed(self, url):
                return url == self.website

            def close(self):
                pass

        return FakePublicClient

    def _row(self, store, operation_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def _review_audits(self, store, application_id):
        with store.engine.connect() as connection:
            return list(connection.execute(select(
                m.audit.c.id, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings())

    def test_company_pause_before_worker_preserves_queue_and_resumes_exactly_once(self):
        case = self._new_case()
        path, operation_id = self._queue_review(case, "company-paused-form-review")
        before = self._row(case.store, operation_id)
        company_id = _application_company_id(case.store, case.application_id)
        pause_company(case.store, company_id)

        class ForbiddenClient:
            def __init__(self, *args, **kwargs):
                raise AssertionError("company-paused worker reached public client")

        paused = self._execute_review(case, operation_id, ForbiddenClient)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], COMPANY_PAUSED_CODE)
        self.assertEqual(self._row(case.store, operation_id), before)
        self.assertEqual(self._review_audits(case.store, case.application_id), [])

        resume_company(case.store, company_id)
        resumed_client = self._review_client(case.route_url)
        completed = self._execute_review(case, operation_id, resumed_client)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(case.store, operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("COMPLETED", None, 1))
        self.assertEqual(row["params"], before["params"])
        self.assertEqual(resumed_client.gets, 1)
        audits = self._review_audits(case.store, case.application_id)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["operation_id"], operation_id)

        replay = self._execute_review(case, operation_id, resumed_client)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY", replay)
        self.assertEqual(resumed_client.gets, 1)
        self.assertEqual(len(self._review_audits(case.store, case.application_id)), 1)
        readback = case.client.get(f"{path}/company-paused-form-review")
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "COMPLETED")

    def test_company_pause_mid_run_requeues_and_reopens_with_exact_resume_readback(self):
        case = self._new_case()
        path, operation_id = self._queue_review(case, "company-paused-mid-run-review")
        before = self._row(case.store, operation_id)
        company_id = _application_company_id(case.store, case.application_id)
        pausing_client = self._review_client(
            case.route_url,
            on_get=lambda _url: pause_company(case.store, company_id),
        )
        paused = self._execute_review(case, operation_id, pausing_client)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], COMPANY_PAUSED_CODE)
        self.assertEqual(pausing_client.gets, 1)
        row = self._row(case.store, operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", COMPANY_PAUSED_CODE, 1))
        self.assertEqual(row["params"], before["params"])
        self.assertIsNone(row["completed_at"])
        self.assertEqual(row["recovery_metadata"]["action"], "RESUME")
        self.assertEqual(self._review_audits(case.store, case.application_id), [])

        case.store.engine.dispose()
        reopened = Store(case.database_url)
        self.addCleanup(reopened.engine.dispose)
        persisted = self._row(reopened, operation_id)
        self.assertEqual((persisted["state"], persisted["error"], persisted["attempt_count"]),
                         ("QUEUED", COMPANY_PAUSED_CODE, 1))
        self.assertEqual(persisted["params"], before["params"])
        with reopened.engine.connect() as connection:
            self.assertTrue(company_pause_state(connection, company_id)["paused"])
        self.assertEqual(self._review_audits(reopened, case.application_id), [])

        reopened_client = TestClient(create_app(
            reopened, "http://127.0.0.1:1", case.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(reopened_client.close)
        paused_readback = reopened_client.get(f"{path}/company-paused-mid-run-review")
        self.assertEqual(paused_readback.status_code, 200, paused_readback.text)
        self.assertEqual(paused_readback.json()["state"], "QUEUED")

        resume_company(reopened, company_id)
        resumed_client = self._review_client(case.route_url)
        completed = self._execute_review(case, operation_id, resumed_client)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        final = self._row(reopened, operation_id)
        self.assertEqual((final["state"], final["error"], final["attempt_count"]),
                         ("COMPLETED", None, 2))
        self.assertEqual(final["params"], before["params"])
        self.assertIsNotNone(final["completed_at"])
        self.assertEqual(resumed_client.gets, 1)
        audits = self._review_audits(reopened, case.application_id)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["operation_id"], operation_id)
        readback = reopened_client.get(f"{path}/company-paused-mid-run-review")
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "COMPLETED")
        self.assertEqual(readback.json()["analysis"]["fields"][0]["name"], "review_field")
        replay = self._execute_review(case, operation_id, resumed_client)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY", replay)
        self.assertEqual(resumed_client.gets, 1)
        self.assertEqual(len(self._review_audits(reopened, case.application_id)), 1)

    def test_company_pause_at_final_audit_fence_requeues_without_receipt(self):
        case = self._new_case()
        path, operation_id = self._queue_review(case, "company-paused-final-fence-review")
        before = self._row(case.store, operation_id)
        normal_client = self._review_client(case.route_url)
        with patch(
            "workers.application_form_review.application_company_pause_reason",
            return_value=COMPANY_PAUSED_CODE,
        ):
            paused = self._execute_review(case, operation_id, normal_client)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], COMPANY_PAUSED_CODE)
        row = self._row(case.store, operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", COMPANY_PAUSED_CODE, 1))
        self.assertEqual(row["params"], before["params"])
        self.assertEqual(self._review_audits(case.store, case.application_id), [])

        resumed_client = self._review_client(case.route_url)
        completed = self._execute_review(case, operation_id, resumed_client)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        final = self._row(case.store, operation_id)
        self.assertEqual((final["state"], final["error"], final["attempt_count"]),
                         ("COMPLETED", None, 2))
        self.assertEqual(len(self._review_audits(case.store, case.application_id)), 1)
        readback = case.client.get(f"{path}/company-paused-final-fence-review")
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "COMPLETED")

    def test_pause_after_review_receipt_commit_finishes_without_second_attempt(self):
        from workers.application_form_review import handle_form_review

        case = self._new_case()
        path, operation_id = self._queue_review(case, "pause-after-review-commit")
        company_id = _application_company_id(case.store, case.application_id)
        client = self._review_client(case.route_url)

        def save_then_pause(*args, **kwargs):
            result = handle_form_review(*args, **kwargs)
            self.assertEqual(len(self._review_audits(case.store, case.application_id)), 1)
            pause_company(case.store, company_id)
            return result

        with patch("workers.tasks.handle_form_review", side_effect=save_then_pause):
            result = self._execute_review(case, operation_id, client)
        self.assertEqual(result["status"], "COMPLETED", result)
        row = self._row(case.store, operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("COMPLETED", None, 1))
        case.store.engine.dispose()
        reopened = Store(case.database_url)
        self.addCleanup(reopened.engine.dispose)
        self.assertEqual(self._row(reopened, operation_id)["state"], "COMPLETED")
        audits = self._review_audits(reopened, case.application_id)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["operation_id"], operation_id)
        readback = case.client.get(f"{path}/pause-after-review-commit")
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "COMPLETED")
        resume_company(reopened, company_id)
        self.assertEqual(self._execute_review(case, operation_id, client)["status"],
                         "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(client.gets, 1)
        self.assertEqual(len(self._review_audits(reopened, case.application_id)), 1)

    def test_pause_after_invalid_review_receipt_does_not_complete(self):
        from workers.application_form_review import handle_form_review

        case = self._new_case()
        _, operation_id = self._queue_review(case, "pause-after-invalid-receipt")
        company_id = _application_company_id(case.store, case.application_id)
        client = self._review_client(case.route_url)

        def save_then_corrupt(*args, **kwargs):
            result = handle_form_review(*args, **kwargs)
            with case.store.engine.begin() as connection:
                connection.execute(m.audit.update().where(
                    m.audit.c.entity_id == case.application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                ).values(payload={"operation_id": "wrong"}))
            pause_company(case.store, company_id)
            return result

        with patch("workers.tasks.handle_form_review", side_effect=save_then_corrupt):
            result = self._execute_review(case, operation_id, client)
        self.assertEqual(result["status"], "PAUSED", result)
        row = self._row(case.store, operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"]),
                         ("QUEUED", COMPANY_PAUSED_CODE, 1))


class CompanyPauseApplicationMockRun154Tests(unittest.TestCase):
    def test_mock_run_company_pause_preserves_queue_and_resumes_same_request_once(self):
        case = pipeline_baseline.ApplicationPipelineTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        path = f"/profiles/fixture/applications/{case.application_id}/mock-run"
        queued = case.client.post(path, json={
            "submit": False, "request_id": "company-paused-mock-run",
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        with case.store.engine.connect() as connection:
            before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        company_id = _application_company_id(case.store, case.application_id)
        pause_company(case.store, company_id)

        def execute_with(stub):
            with patch.dict("os.environ", {
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_DATABASE_URL": f"sqlite:///{case.database.as_posix()}",
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                "MJOBS_OUTPUT_DIR": str(case.root),
            }), patch("workers.tasks.apply_mock", side_effect=stub) as adapter:
                result = execute_operation(operation_id)
            return result, adapter

        paused, adapter = execute_with(
            lambda *args, **kwargs: self.fail("company-paused worker reached mock adapter"),
        )
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], COMPANY_PAUSED_CODE)
        self.assertEqual(adapter.call_count, 0)
        with case.store.engine.connect() as connection:
            paused_row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(paused_row, before)

        resume_company(case.store, company_id)
        completed, adapter = execute_with(lambda *args, **kwargs: {"state": "DRY_RUN_COMPLETE"})
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(adapter.call_count, 1)
        with case.store.engine.connect() as connection:
            final = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual((final["state"], final["error"], final["attempt_count"]),
                         ("COMPLETED", None, 1))
        self.assertEqual(final["params"], before["params"])
        replay, adapter = execute_with(lambda *args, **kwargs: self.fail("replay reached adapter"))
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY", replay)
        self.assertEqual(adapter.call_count, 0)


class CompanyPauseApplicationDryRun154Tests(unittest.TestCase):
    _new_store = dry_run_baseline.ControlledApplicationDryRunTests._new_store
    setUp = dry_run_baseline.ControlledApplicationDryRunTests.setUp
    tearDown = dry_run_baseline.ControlledApplicationDryRunTests.tearDown
    path = dry_run_baseline.ControlledApplicationDryRunTests.path
    execute = dry_run_baseline.ControlledApplicationDryRunTests.execute
    review_and_queue = dry_run_baseline.ControlledApplicationDryRunTests.review_and_queue

    def test_company_pause_during_preparation_blocks_without_receipt(self):
        _, body, queued = self.review_and_queue("company-paused-dry-run")
        company_id = _application_company_id(self.store, self.application_id)

        def synthetic_browser(*args, **kwargs):
            pause_company(self.store, company_id)
            kwargs["check"]()
            return {"documents": [], "pages": []}

        with patch.object(dry_run_service, "run_browser", synthetic_browser):
            result = self.execute(queued["operation_id"])
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], COMPANY_PAUSED_CODE)
        saved = self.client.get(self.path() + "/runs/" + body["request_id"]).json()
        self.assertEqual(saved["state"], "BLOCKED")
        self.assertEqual(saved["error_code"], COMPANY_PAUSED_CODE)
        self.assertIsNone(saved["receipt"])
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(
                m.operations.c.state, m.operations.c.error, m.operations.c.attempt_count,
            ).where(m.operations.c.id == queued["operation_id"])).one()
            receipts = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == dry_run_service.KIND,
            )).all()
        self.assertEqual(tuple(row), ("BLOCKED", COMPANY_PAUSED_CODE, 1))
        self.assertEqual(receipts, [])

    def test_company_pause_before_start_preserves_dry_run_and_resumes_exactly_once(self):
        from workers import tasks as worker_tasks

        _, body, queued = self.review_and_queue("company-paused-before-dry-run")
        operation_id = queued["operation_id"]
        company_id = _application_company_id(self.store, self.application_id)
        with self.store.engine.connect() as connection:
            before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
            audit_before = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.application_id,
            ).order_by(m.audit.c.id)).scalars())

        pause_company(self.store, company_id)
        with patch.object(
            worker_tasks, "execute_controlled_dry_run",
            side_effect=AssertionError("company-paused dry-run reached preparation"),
        ) as preparation:
            paused = self.execute(operation_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], COMPANY_PAUSED_CODE)
        preparation.assert_not_called()
        self.assertEqual(self._row(self.store, operation_id), before)
        with self.store.engine.connect() as connection:
            self.assertEqual(list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.application_id,
            ).order_by(m.audit.c.id)).scalars()), audit_before)
        self.assertEqual(self.store.count("application_attempts"), 0)
        paused_readback = self.client.get(self.path() + "/runs/" + body["request_id"]).json()
        self.assertEqual(paused_readback["state"], "QUEUED")
        self.assertIsNone(paused_readback["receipt"])

        self.store.engine.dispose()
        reopened = Store(self.database_url)
        reopened_client = None
        try:
            persisted = self._row(reopened, operation_id)
            self.assertEqual((persisted["state"], persisted["error"], persisted["attempt_count"]),
                             ("QUEUED", None, 0))
            self.assertEqual(persisted["params"], before["params"])
            with reopened.engine.connect() as connection:
                self.assertTrue(company_pause_state(connection, company_id)["paused"])
                receipts = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == dry_run_service.KIND,
                )).all()
            self.assertEqual(receipts, [])

            reopened_client = TestClient(create_app(
                reopened, "http://127.0.0.1:1", self.root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            ))
            resume_company(reopened, company_id)
            browser_calls = []

            def synthetic_browser(*args, **kwargs):
                browser_calls.append(True)
                return {"documents": [], "pages": []}

            with patch.object(dry_run_service, "run_browser", synthetic_browser):
                completed = self.execute(operation_id)
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertEqual(len(browser_calls), 1)
            final = self._row(reopened, operation_id)
            self.assertEqual((final["state"], final["error"], final["attempt_count"]),
                             ("COMPLETED", None, 1))
            self.assertEqual(final["params"], before["params"])
            with reopened.engine.connect() as connection:
                receipts = list(connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == dry_run_service.KIND,
                )).scalars())
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["operation_id"], operation_id)
            self.assertFalse(receipts[0]["submission_enabled"])
            self.assertFalse(receipts[0]["provider_acceptance_claimed"])
            self.assertEqual(reopened.count("application_attempts"), 0)
            readback = reopened_client.get(self.path() + "/runs/" + body["request_id"])
            self.assertEqual(readback.status_code, 200, readback.text)
            self.assertEqual(readback.json()["state"], "COMPLETED")
            self.assertEqual(readback.json()["receipt"], receipts[0])
            replay = self.execute(operation_id)
            self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY", replay)
            self.assertEqual(len(browser_calls), 1)
            with reopened.engine.connect() as connection:
                self.assertEqual(len(list(connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == dry_run_service.KIND,
                )).scalars())), 1)
        finally:
            if reopened_client is not None:
                reopened_client.close()
            reopened.engine.dispose()

    def _row(self, store, operation_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())


if __name__ == "__main__":
    unittest.main()
