"""MJ-REQ-123: a saved automation mode restricts application runs.

API, SQLite and the worker entry point only. Every refusal happens before a
browser starts; nothing is submitted anywhere.
"""
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.application_automation_modes import set_application_automation_mode
from services.applications.attempt_history import AttemptConflict
from services.applications.run_requests import application_retry_blocker
from tests.integration import test_application_run_requests as run_flow
from tests.integration import test_controlled_application_dry_run as controlled_flow
from workers.tasks import execute_operation

MANUAL = "APPLICATION_AUTOMATION_MODE_MANUAL"
ASSISTED = "APPLICATION_AUTOMATION_MODE_ASSISTED_NO_SUBMIT"


def _select(store, application_id, mode, revision=0):
    return set_application_automation_mode(
        store, "fixture", application_id, mode=mode,
        expected_revision=revision, request_id=f"select-{mode}-{revision}")


class ApplicationRunModeTests(unittest.TestCase):
    setUp = run_flow.ApplicationRunRequestTests.setUp
    tearDown = run_flow.ApplicationRunRequestTests.tearDown
    queue = run_flow.ApplicationRunRequestTests.queue
    operation = run_flow.ApplicationRunRequestTests.operation

    def assert_refused(self, code, **kwargs):
        with self.assertRaisesRegex(AttemptConflict, f"^{code}$"):
            self.queue(**kwargs)
        self.assertEqual(self.store.count("worker_operations"), 0)

    def test_manual_refuses_dry_run_and_submission(self):
        _select(self.store, self.app_id, "MANUAL")
        self.assert_refused(MANUAL, submit=False)
        self.assert_refused(MANUAL, submit=True)

    def test_assisted_allows_dry_run_and_refuses_submission(self):
        _select(self.store, self.app_id, "ASSISTED")
        self.assert_refused(ASSISTED, submit=True)
        self.assertEqual(self.queue()["state"], "QUEUED")

    def test_unset_and_review_before_submit_keep_reviewed_submission(self):
        first = self.queue("unset", submit=True)
        self.assertEqual(first["state"], "QUEUED")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).values(state="CANCELLED"))
        _select(self.store, self.app_id, "REVIEW_BEFORE_SUBMIT")
        self.assertEqual(self.queue("reviewed", submit=True)["state"], "QUEUED")

    def test_latest_selection_wins(self):
        _select(self.store, self.app_id, "MANUAL")
        _select(self.store, self.app_id, "REVIEW_BEFORE_SUBMIT", 1)
        self.assertEqual(self.queue(submit=True)["state"], "QUEUED")

    def test_api_refuses_both_request_contracts(self):
        _select(self.store, self.app_id, "MANUAL")
        api = create_app(self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE")
        path = f"/profiles/fixture/applications/{self.app_id}/mock-run"
        with TestClient(api) as client:
            for body in ({"submit": False}, {"submit": False, "request_id": "api-manual"}):
                response = client.post(path, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["code"], MANUAL)
        self.assertEqual(self.store.count("worker_operations"), 0)

    def test_mode_saved_after_queueing_stops_worker_and_retry(self):
        first = self.queue("queued-then-assisted", submit=True)
        _select(self.store, self.app_id, "ASSISTED")
        # Recovering the earlier acknowledgement stays available and queues nothing.
        self.assertTrue(self.queue("queued-then-assisted", submit=True)["replayed"])
        with patch.dict(os.environ, {
            "MJOBS_OPERATION_MODE": "FIXTURE", "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch("workers.tasks.apply_mock",
                  side_effect=AssertionError("mode must stop the run first")):
            execute_operation(first["operation_id"])
        operation = self.operation(first["operation_id"])
        self.assertEqual((operation["state"], operation["error"]), ("BLOCKED", ASSISTED))
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.begin() as connection:
            self.assertEqual(application_retry_blocker(connection, operation), ASSISTED)


class ControlledDryRunModeTests(unittest.TestCase):
    _new_store = controlled_flow.ControlledApplicationDryRunTests._new_store
    tearDown = controlled_flow.ControlledApplicationDryRunTests.tearDown
    path = controlled_flow.ControlledApplicationDryRunTests.path
    execute = controlled_flow.ControlledApplicationDryRunTests.execute
    review_and_queue = controlled_flow.ControlledApplicationDryRunTests.review_and_queue

    def setUp(self):
        # The shared controlled-run setup plus an ATS-shaped route.
        controlled_flow.ControlledApplicationDryRunTests.setUp(self)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.store.application(self.application_id)["route_id"],
            ).values(provider="greenhouse",
                     url="https://boards.greenhouse.io/example/jobs/12345"))

    def test_manual_saved_after_queueing_stops_the_fill_and_new_runs(self):
        _, body, queued = self.review_and_queue()
        _select(self.store, self.application_id, "MANUAL")
        with patch("services.applications.controlled_dry_run.run_browser",
                   side_effect=AssertionError("manual mode must not open a browser")):
            self.execute(queued["operation_id"])
        receipt = self.client.get(self.path() + "/runs/" + body["request_id"]).json()
        self.assertEqual(receipt["state"], "BLOCKED", receipt)
        refused = self.client.post(self.path() + "/runs", json={
            **body, "request_id": "manual-new-run"})
        self.assertEqual(refused.status_code, 409, refused.text)


if __name__ == "__main__":
    unittest.main()
