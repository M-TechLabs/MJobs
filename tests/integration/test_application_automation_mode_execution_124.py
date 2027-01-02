"""MJ-REQ-123: a saved automation mode restricts application runs.

API, SQLite and the worker entry point only. Every refusal happens before a
browser starts; nothing is submitted anywhere.
"""
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.application_automation_modes import set_application_automation_mode
from packages.persistence.store import Store, now
from services.applications import controlled_dry_run
from services.applications.attempt_history import AttemptConflict
from services.applications.run_requests import application_retry_blocker
from tests.integration import test_application_run_requests as run_flow
from tests.integration import test_controlled_application_dry_run as controlled_flow
from workers.tasks import execute_operation
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")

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

    def test_replay_without_request_id_returns_the_earlier_receipt(self):
        api = create_app(self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE")
        path = f"/profiles/fixture/applications/{self.app_id}/mock-run"
        with TestClient(api) as client:
            first = client.post(path, json={"submit": False})
            self.assertEqual(first.status_code, 202, first.text)
            _select(self.store, self.app_id, "MANUAL")
            replay = client.post(path, json={"submit": False})
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json(), first.json())
            # A different intent has no earlier receipt and stays refused.
            refused = client.post(path, json={"submit": True})
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"]["code"], MANUAL)
        self.assertEqual(self.store.count("worker_operations"), 1)

    def execute_mock(self, operation_id, *, failure=None):
        with patch.dict(os.environ, {
            "MJOBS_OPERATION_MODE": "FIXTURE", "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch("workers.tasks.apply_mock", side_effect=failure or AssertionError(
                "mode must stop the run first")) as adapter:
            execute_operation(operation_id)
        if failure is None:
            adapter.assert_not_called()
        else:
            adapter.assert_called_once()

    def test_mode_saved_after_queueing_stops_worker_and_retry(self):
        first = self.queue("queued-then-assisted", submit=True)
        _select(self.store, self.app_id, "ASSISTED")
        # Recovering the earlier acknowledgement stays available and queues nothing.
        self.assertTrue(self.queue("queued-then-assisted", submit=True)["replayed"])
        self.execute_mock(first["operation_id"])
        operation = self.operation(first["operation_id"])
        self.assertEqual((operation["state"], operation["error"]), ("BLOCKED", ASSISTED))
        self.assertEqual(self.store.count("application_attempts"), 0)
        with self.store.engine.begin() as connection:
            self.assertEqual(application_retry_blocker(connection, operation), ASSISTED)

    def test_mode_changes_survive_dead_letter_retry_and_restart(self):
        base = f"/profiles/fixture/applications/{self.app_id}"
        mode_path = base + "/automation-mode"
        run_path = base + "/mock-run"
        intent = {"request_id": "reviewed-submit", "submit": True}
        before = self.store.application(self.app_id)

        def open_client():
            return TestClient(create_app(
                self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))

        def restart():
            self.store.engine.dispose()
            self.store = Store(self.store.url)
            return open_client()

        def choose(client, mode, revision):
            response = client.put(mode_path, json={
                "mode": mode, "expected_revision": revision,
                "request_id": f"choice-{revision}-{mode}",
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["mode"], mode)
            self.assertEqual(response.json()["revision"], revision + 1)

        def assert_saved(client, mode, revision):
            saved = client.get(mode_path).json()
            self.assertEqual((saved["mode"], saved["revision"]), (mode, revision))
            self.assertFalse(saved["external_submission_enabled"])

        with open_client() as client:
            choose(client, "REVIEW_BEFORE_SUBMIT", 0)
            admitted = client.post(run_path, json=intent)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            op_id = admitted.json()["operation_id"]
            retry_path = f"/operations/{op_id}/retry"
            # Fail before any physical action. Let the worker create the dead letter.
            self.execute_mock(op_id, failure=RuntimeError("fixture unavailable"))
            failed = self.operation(op_id)
            self.assertEqual((failed["state"], failed["error"]), ("DEAD_LETTERED", "RuntimeError"))
            choose(client, "ASSISTED", 1)

        with restart() as client:
            assert_saved(client, "ASSISTED", 2)
            listed, = client.get("/operations/dead-letter-queue").json()["operations"]
            self.assertEqual(listed["id"], op_id)
            self.assertFalse(listed["retryable"])
            self.assertEqual(listed["retry_blocked_reason"], ASSISTED)
            denied = client.post(retry_path)
            self.assertEqual(denied.status_code, 409, denied.text)
            self.assertEqual(denied.json()["detail"]["code"], ASSISTED)
            self.assertEqual(self.operation(op_id), failed)

            choose(client, "REVIEW_BEFORE_SUBMIT", 2)
            retry = client.post(retry_path)
            self.assertEqual(retry.status_code, 202, retry.text)
            self.assertEqual(retry.json(), {"operation_id": op_id, "state": "QUEUED"})
            choose(client, "ASSISTED", 3)
            queued = self.operation(op_id)
            self.assertEqual(queued["state"], "QUEUED")
            unavailable = client.put(mode_path, json={
                "mode": "AUTO_SUBMIT", "expected_revision": 4, "request_id": "auto",
            })
            self.assertEqual(unavailable.status_code, 409, unavailable.text)
            self.assertEqual(unavailable.json()["detail"]["code"],
                             "AUTO_SUBMIT_UNAVAILABLE_EXTERNAL_SUBMISSION_DISABLED")

        with restart() as client:
            assert_saved(client, "ASSISTED", 4)
            self.assertEqual(self.operation(op_id), queued)
            self.execute_mock(op_id)
            blocked = self.operation(op_id)
            self.assertEqual((blocked["state"], blocked["error"]), ("BLOCKED", ASSISTED))
            self.assertEqual(blocked["params"], failed["params"])
            self.assertEqual(blocked["retry_count"], failed["retry_count"] + 1)
            # ASSISTED still permits a fill. MANUAL must stop that too.
            fill = client.post(run_path, json={"request_id": "fill", "submit": False})
            self.assertEqual(fill.status_code, 202, fill.text)
            fill_id = fill.json()["operation_id"]
            choose(client, "MANUAL", 4)

        with restart() as client:
            assert_saved(client, "MANUAL", 5)
            self.execute_mock(fill_id)
            receipt = client.get(run_path + "s/fill").json()
            self.assertEqual((receipt["state"], receipt["error_code"]), ("BLOCKED", MANUAL))
            replay = client.post(run_path, json=intent)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json(), {
                **admitted.json(), "state": "BLOCKED", "error_code": ASSISTED, "replayed": True,
            })
            self.assertEqual(self.operation(op_id), blocked)
            self.assertEqual(self.store.count("worker_operations"), 2)
            self.assertEqual(self.store.count("application_attempts"), 0)
            self.assertEqual(self.store.application(self.app_id), before)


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
        self.assertEqual(receipt["error_code"], MANUAL)
        refused = self.client.post(self.path() + "/runs", json={
            **body, "request_id": "manual-new-run"})
        self.assertEqual(refused.status_code, 409, refused.text)

    def test_manual_refuses_dead_letter_retry_and_listing(self):
        _, _, queued = self.review_and_queue()
        operation_id = queued["operation_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(state="DEAD_LETTERED"))

        def listed():
            rows = self.client.get("/operations/dead-letter-queue").json()["operations"]
            return next(row for row in rows if row["id"] == operation_id)

        self.assertTrue(listed()["retryable"])
        _select(self.store, self.application_id, "MANUAL")
        self.assertFalse(listed()["retryable"])
        self.assertEqual(listed()["retry_blocked_reason"], MANUAL)
        refused = self.client.post(f"/operations/{operation_id}/retry")
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], MANUAL)
        with self.store.engine.connect() as connection:
            state = connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id)).scalar_one()
        self.assertEqual(state, "DEAD_LETTERED")

    def test_manual_saved_before_the_receipt_lock_commits_no_receipt(self):
        _, body, queued = self.review_and_queue()
        calls = []

        def browser(current, prepared, supporting, **kwargs):
            calls.append("browser")
            return {"documents": [], "pages": []}

        real_scope = controlled_dry_run.lock_scope

        def switch_before_final_lock(connection, profile_id, application_id):
            # The final transaction is the first scope lock after the browser.
            # Write the selection on its connection: SQLite has one writer.
            real_scope(connection, profile_id, application_id)
            if calls == ["browser"]:
                calls.append("switched")
                connection.execute(m.application_automation_mode_changes.insert().values(
                    id="late-manual", profile_id=profile_id,
                    application_id=application_id, mode="MANUAL",
                    expected_revision=0, revision=1, request_id="late-manual",
                    created_at=now()))

        with patch.object(controlled_dry_run, "run_browser", browser), patch.object(
                controlled_dry_run, "lock_scope", switch_before_final_lock):
            self.execute(queued["operation_id"])
        self.assertEqual(calls, ["browser", "switched"])
        receipt = self.client.get(self.path() + "/runs/" + body["request_id"]).json()
        self.assertEqual((receipt["state"], receipt["error_code"]), ("BLOCKED", MANUAL))
        self.assertIsNone(receipt["receipt"])


if __name__ == "__main__":
    unittest.main()
