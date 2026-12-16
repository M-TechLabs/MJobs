"""Application pause gates new and already queued work without losing requests."""
from unittest.mock import patch
import unittest

from sqlalchemy import select

from packages.persistence import models as m
from workers.tasks import execute_operation


class ApplicationPauseResume154Tests(unittest.TestCase):
    def _set_controls(self, case, application_id, *, request_id, paused):
        response = case.client.put(
            f"/profiles/fixture/applications/{application_id}/controlled-dry-run/controls",
            json={"request_id": request_id, "paused": paused, "daily_limit": 10},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["controls"]["paused"], paused)

    def _execute(self, case, operation_id, *, patch_target, stub):
        database_url = getattr(case, "database_url", None)
        if database_url is None:
            database_url = f"sqlite:///{case.database.as_posix()}"
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(case.root),
        }), patch(patch_target, side_effect=stub) as mocked:
            result = execute_operation(operation_id)
        return result, mocked

    def test_mock_run_pause_refuses_before_queue_defers_claim_and_resumes_same_request(self):
        from tests.integration.test_application_pipeline import ApplicationPipelineTests

        case = ApplicationPipelineTests()
        case.setUp()
        try:
            application_id = case.application_id
            path = f"/profiles/fixture/applications/{application_id}"
            self._set_controls(case, application_id, request_id="pause-before-mock-run", paused=True)
            legacy_refused = case.client.post(path + "/mock-run", json={"submit": False})
            self.assertEqual(legacy_refused.status_code, 409, legacy_refused.text)
            self.assertEqual(legacy_refused.json()["detail"]["code"],
                             "APPLICATION_AUTOMATION_PAUSED")
            refused = case.client.post(path + "/mock-run", json={
                "submit": False, "request_id": "paused-mock-run",
            })
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"]["code"], "APPLICATION_AUTOMATION_PAUSED")
            with case.store.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.operations.c.id).where(
                    m.operations.c.kind == "APPLY_MOCK",
                    m.operations.c.entity_id == application_id,
                )).all(), [])
                self.assertEqual(connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_RUN_REQUESTED_V1",
                )).all(), [])

            self._set_controls(case, application_id, request_id="resume-mock-run", paused=False)
            queued = case.client.post(path + "/mock-run", json={
                "submit": False, "request_id": "resumable-mock-run",
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]
            self._set_controls(case, application_id, request_id="pause-after-mock-queue", paused=True)
            replay = case.client.post(path + "/mock-run", json={
                "submit": False, "request_id": "resumable-mock-run",
            })
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(replay.json()["operation_id"], operation_id)

            with case.store.engine.connect() as connection:
                before_worker_audit = list(connection.execute(select(
                    m.audit.c.id, m.audit.c.action, m.audit.c.payload,
                ).where(m.audit.c.entity_id == application_id).order_by(m.audit.c.id)).mappings())
            paused_result, unused_adapter = self._execute(
                case, operation_id, patch_target="workers.tasks.apply_mock",
                stub=lambda *args, **kwargs: self.fail("paused worker reached mock adapter"),
            )
            self.assertEqual(paused_result["status"], "PAUSED")
            with case.store.engine.connect() as connection:
                operation = connection.execute(select(
                    m.operations.c.state, m.operations.c.attempt_count,
                ).where(m.operations.c.id == operation_id)).one()
                after_worker_audit = list(connection.execute(select(
                    m.audit.c.id, m.audit.c.action, m.audit.c.payload,
                ).where(m.audit.c.entity_id == application_id).order_by(m.audit.c.id)).mappings())
            self.assertEqual(tuple(operation), ("QUEUED", 0))
            self.assertEqual(after_worker_audit, before_worker_audit)

            self._set_controls(case, application_id, request_id="resume-after-mock-queue", paused=False)
            completed, adapter = self._execute(
                case, operation_id, patch_target="workers.tasks.apply_mock",
                stub=lambda *args, **kwargs: {"state": "DRY_RUN_COMPLETE"},
            )
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertEqual(adapter.call_count, 1)
            with case.store.engine.connect() as connection:
                operation = connection.execute(select(
                    m.operations.c.state, m.operations.c.attempt_count,
                ).where(m.operations.c.id == operation_id)).one()
                request_count = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_RUN_REQUESTED_V1",
                )).all()
            self.assertEqual(tuple(operation), ("COMPLETED", 1))
            self.assertEqual(len(request_count), 1)
        finally:
            case.tearDown()

    def test_form_review_pause_refuses_before_queue_defers_claim_and_resumes_once(self):
        from tests.integration.test_application_form_review_flow import ApplicationFormReviewFlowTests

        case = ApplicationFormReviewFlowTests()
        case.setUp()
        try:
            application_id = case.application_id
            base = f"/profiles/fixture/applications/{application_id}"
            queue_path = base + "/form-reviews"
            self._set_controls(case, application_id, request_id="pause-before-form-review", paused=True)
            refused = case.client.post(queue_path, json={"request_id": "paused-form-review"})
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"]["code"], "APPLICATION_AUTOMATION_PAUSED")
            with case.store.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.operations.c.id).where(
                    m.operations.c.kind == "APPLICATION_FORM_REVIEW",
                    m.operations.c.entity_id == application_id,
                )).all(), [])
                self.assertEqual(connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                )).all(), [])

            self._set_controls(case, application_id, request_id="resume-form-review", paused=False)
            queued = case.client.post(queue_path, json={"request_id": "resumable-form-review"})
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]
            self._set_controls(case, application_id, request_id="pause-after-form-queue", paused=True)
            replay = case.client.post(queue_path, json={"request_id": "resumable-form-review"})
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json()["operation_id"], operation_id)

            with case.store.engine.connect() as connection:
                before_worker_audit = list(connection.execute(select(
                    m.audit.c.id, m.audit.c.action, m.audit.c.payload,
                ).where(m.audit.c.entity_id == application_id).order_by(m.audit.c.id)).mappings())
            paused_result, unused_client = self._execute(
                case, operation_id, patch_target="workers.tasks.PublicCompanyClient",
                stub=lambda *args, **kwargs: self.fail("paused worker reached source client"),
            )
            self.assertEqual(paused_result["status"], "PAUSED")
            with case.store.engine.connect() as connection:
                operation = connection.execute(select(
                    m.operations.c.state, m.operations.c.attempt_count,
                ).where(m.operations.c.id == operation_id)).one()
                after_worker_audit = list(connection.execute(select(
                    m.audit.c.id, m.audit.c.action, m.audit.c.payload,
                ).where(m.audit.c.entity_id == application_id).order_by(m.audit.c.id)).mappings())
            self.assertEqual(tuple(operation), ("QUEUED", 0))
            self.assertEqual(after_worker_audit, before_worker_audit)

            self._set_controls(case, application_id, request_id="resume-after-form-queue", paused=False)
            class FakeResponse:
                headers = {"content-type": "text/html; charset=utf-8"}
                content = b"<form><input id='name' name='name' type='text'></form>"

            class FakePublicClient:
                gets = 0

                def __init__(self, url, check=None, total_timeout=None):
                    self.url = url
                    self.check = check

                def get(self, url):
                    type(self).gets += 1
                    self.check()
                    response = FakeResponse()
                    response.url = url
                    return response

                def allowed(self, url):
                    return url == self.url

                def close(self):
                    pass

            completed, public_client = self._execute(
                case, operation_id, patch_target="workers.tasks.PublicCompanyClient",
                stub=FakePublicClient,
            )
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertEqual(public_client.call_count, 1)
            self.assertEqual(FakePublicClient.gets, 1)
            with case.store.engine.connect() as connection:
                operation = connection.execute(select(
                    m.operations.c.state, m.operations.c.attempt_count,
                ).where(m.operations.c.id == operation_id)).one()
                reviews = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_FORM_REVIEW",
                )).all()
            self.assertEqual(tuple(operation), ("COMPLETED", 1))
            self.assertEqual(len(reviews), 1)
        finally:
            case.tearDown()


if __name__ == "__main__":
    unittest.main()
