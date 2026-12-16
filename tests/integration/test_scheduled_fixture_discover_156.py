"""Scheduled fixture DISCOVER: real scheduler enqueue and durable worker completion.

Offline SQLite/worker proof only. The configured source uses a synthetic
in-memory adapter; no Redis, RQ, Docker, provider, or public network is used.
The normal source-policy scheduler persists no request identity, so this test
intentionally does not claim an aggregator v2 child request.
"""
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_sources
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.discovery.sources.contract import (
    CollectionStrategy,
    SearchBatch,
    SourceCapabilities,
    SourceCapability,
    SourceCompany,
    SourceItem,
)
from services.discovery.sources.registry import SourceAdapterRegistry
from services.discovery.sources.remoteok import RemoteOK
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


AT = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


class _ScheduledFixtureAdapter(RemoteOK):
    def __init__(self, _source, *, transport=None, check=None):
        if transport is not None:
            raise AssertionError("Synthetic scheduled fixture never accepts a transport")
        super().__init__(transport=None, check=check)

    def capabilities(self):
        return SourceCapabilities(
            CollectionStrategy.API,
            frozenset({SourceCapability.DISCOVERY}),
        )

    def search(self):
        company = SourceCompany(
            identity_parts=("scheduled-fixture-company", "synthetic-employer"),
            name="Synthetic Employer",
            domain="https://synthetic.example.invalid",
        )
        item = SourceItem({
            "id": 15601,
            "position": "Synthetic Systems Engineer",
            "company": "Synthetic Employer",
            "location": "Remote",
            "description": "Maintain synthetic fixture systems and Python services.",
            "url": "https://synthetic.example.invalid/jobs/15601",
        }, company)
        return SearchBatch(
            endpoint="https://fixture.invalid/jobs",
            items=(item,),
            complete_inventory=True,
        )


class ScheduledFixtureDiscoverTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-scheduled-fixture-discover-156-")
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'scheduled.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.registry = SourceAdapterRegistry((
            ("fixture_scheduled", _ScheduledFixtureAdapter),
        ))
        self.source_id = configure_source(
            self.store,
            "scheduled-fixture",
            provider="fixture_scheduled",
            registry=self.registry,
            poll_interval=300,
            jitter_seconds=0,
        )
        save_search_profile(self.store, {
            "id": "scheduled-fixture-search",
            "profile_id": "fixture",
            "name": "Scheduled fixture source policy",
            "enabled": True,
            "source_ids": [self.source_id],
        })

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_scheduler_enqueues_and_worker_completion_persists_same_operation_attempt_after_reopen(self):
        tick = schedule_due_sources(self.store, at=AT)
        scheduled = [row for row in tick["scheduled"] if row["source_id"] == self.source_id]
        self.assertEqual(len(scheduled), 1, tick)
        self.assertEqual(tick["saved_searches"]["scheduled"], [])
        self.assertEqual(tick["company_sources"]["scheduled"], [])
        self.assertEqual(tick["fixture_company_sources"]["scheduled"], [])
        operation_id = scheduled[0]["operation_id"]

        with self.store.engine.connect() as connection:
            queued = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(queued["kind"], "DISCOVER")
        self.assertEqual(queued["entity_id"], "fixture")
        self.assertEqual(queued["state"], "QUEUED")
        self.assertEqual(queued["attempt_count"], 0)
        self.assertEqual(queued["params"], {
            "source_id": self.source_id,
            "profile_ids": ["fixture"],
            "scheduled_for": "initial",
            "scheduler": "source-policy-v1",
        })
        self.assertNotIn("request_id", queued["params"])

        environment = {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }
        with patch.dict(os.environ, environment):
            result = execute_operation(operation_id, source_registry=self.registry)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(result["operation_id"], operation_id)

        with self.store.engine.connect() as connection:
            completed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
            audit_query = select(m.audit).where(
                m.audit.c.entity_id == operation_id,
                m.audit.c.action.in_((
                    "OPERATION_ATTEMPT_STARTED", "OPERATION_ATTEMPT_FINISHED")),
            )
            terminal = [dict(row) for row in connection.execute(audit_query).mappings()]
        self.assertEqual((completed["id"], completed["state"], completed["attempt_count"]),
                         (operation_id, "COMPLETED", 1))
        self.assertEqual(completed["retry_count"], 0)
        self.assertEqual(completed["error"], None)
        self.assertEqual(completed["progress"], 100)
        self.assertIsNotNone(completed["completed_at"])
        self.assertIsNone(completed["lease_expires_at"])
        started = [row for row in terminal
                   if row["action"] == "OPERATION_ATTEMPT_STARTED"]
        finished = [row for row in terminal
                    if row["action"] == "OPERATION_ATTEMPT_FINISHED"]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["payload"]["attempt_count"], 1)
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["payload"]["state"], "COMPLETED")
        self.assertEqual(finished[0]["payload"]["attempt_count"], 1)

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            with reopened.engine.connect() as connection:
                rows = list(connection.execute(select(m.operations)).mappings())
                saved = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one())
            self.assertEqual([row["id"] for row in rows], [operation_id])
            self.assertEqual((saved["id"], saved["state"], saved["attempt_count"]),
                             (operation_id, "COMPLETED", 1))
            self.assertEqual(saved["retry_count"], 0)
            self.assertEqual(saved["error"], None)
            self.assertEqual(saved["progress"], 100)
            self.assertEqual(saved["params"], queued["params"])
            self.assertIsNotNone(saved["completed_at"])
            self.assertIsNone(saved["lease_expires_at"])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
