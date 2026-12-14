"""Dedicated ordinary mock fixture oracle for MJ-REQ-140 structural receipts."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.form_classification_receipts import ACTION
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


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
        job = next(row for row in self.store.jobs()
                   if row["requisition"] == "B")
        return prepare(self.store, job["id"], "fixture", self.root)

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
            self.assertEqual(result["state"], "CONFIRMED")
            self.assertEqual(self.receipt_rows(application_id), [])


if __name__ == "__main__":
    unittest.main()
