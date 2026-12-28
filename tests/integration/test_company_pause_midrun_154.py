"""Mid-run company pause regression, retained from d2968582 (Refs #154)."""
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import select
from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pause import COMPANY_PAUSED_CODE, company_pause_state, pause_company, resume_company
from tests.integration import test_application_form_review_flow as form_review_baseline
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
