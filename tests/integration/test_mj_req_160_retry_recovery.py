"""Issue #161 transient recovery and uncertain-outcome safety on SQLite."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.durable_evaluation import queue_evaluation
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.applications.run_requests import queue_mock_run
from tests.ai_processing_fixture import with_ai_processing
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.operations import claim, recover_expired


class Requirement160RetryRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-req160-retry-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(with_ai_processing(dict(PROFILE)))
        self.store.save_ai_task_settings(
            "fixture", {"job_scoring": {"provider": "ollama", "model": "synthetic"}}
        )
        with fixture_server() as origin:
            self.origin = origin
            discover(self.store, origin, "fixture")
        self.application_id = prepare(
            self.store, self.store.jobs("fixture")[0]["id"], "fixture", self.root
        )

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id
            )).mappings().one())

    def expire(self, operation_id):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(lease_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()))

    def test_mixed_expiry_requeues_only_safe_work_and_fences_uncertain_calls(self):
        # A pre-admission queue disconnect retains the same durable operation.
        transient = enqueue_operation(self.store, "DISCOVER", "fixture", {"rescore_only": True})
        # These calls have crossed their uncertainty boundaries and must not be
        # automatically repeated: AI provider call started, browser submission uncertain.
        ai = queue_evaluation(self.store, "fixture", "synthetic-retry-request-160")["operation_id"]
        with self.store.engine.begin() as connection:
            batch = connection.execute(select(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == ai
            )).mappings().one()
            states = {key: {"state": "CALL_STARTED"} for key in batch["candidate_states"]}
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == ai
            ).values(candidate_states=states))

        application = queue_mock_run(
            self.store, "fixture", self.application_id, submit=True,
            request_id="synthetic-retry-request-application-160",
        )["operation_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id
            ).values(state="SUBMISSION_UNCONFIRMED"))

        for operation_id in (transient, ai, application):
            self.assertIsNotNone(claim(self.store, operation_id))
            self.expire(operation_id)

        self.assertEqual(recover_expired(self.store), 3)
        self.assertEqual(self.operation(transient)["state"], "QUEUED")
        self.assertEqual(self.operation(ai)["state"], "BLOCKED")
        self.assertEqual(self.operation(ai)["error"], "AI_PROVIDER_OUTCOME_UNKNOWN")
        self.assertEqual(self.operation(application)["state"], "QUEUED")
        self.assertEqual(self.operation(application)["error"], "RECONCILIATION_REQUIRED")
        self.assertEqual(self.store.application(self.application_id)["state"], "SUBMISSION_UNCONFIRMED")


if __name__ == "__main__":
    unittest.main()
