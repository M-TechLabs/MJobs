"""Synthetic #148: an ambiguous all-sources request preserves prior history."""
import os
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import identity, upsert
from tests.integration.test_distinct_application_channels_148 import (
    DistinctApplicationsFixture as ChannelFixture,
)
from tests.integration.test_submit_once_all_sources_148 import block_outside_network


class TestAllSourcesRefusalRetention(ChannelFixture):
    def test_unproven_destination_refuses_without_altering_record_or_queuing_work(self):
        application_id = identity(self.job_id, "fixture")
        with self.store.engine.begin() as connection:
            upsert(connection, m.applications, {
                "id": application_id, "job_id": self.job_id,
                "route_id": self.route_gh, "profile_id": "fixture",
                "profile_version": self.store.profile("fixture")["version"],
                "state": "CONFIRMED", "target": "MOCK", "fact_ids": [],
                "trace": [], "document_version": 1,
                "confirmation": "synthetic-confirmation",
                "created_at": "2026-12-01T12:00:00Z",
                "submitted_at": "2026-12-01T12:01:00Z",
            })
        with self.store.engine.connect() as connection:
            before = [dict(row) for row in connection.execute(select(m.applications)).mappings()]
            operations_before = [dict(row) for row in connection.execute(select(m.operations)).mappings()]
        env = {
            "MJOBS_DATABASE_URL": self.url, "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1", "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        }
        with patch.dict(os.environ, env), block_outside_network() as blocked:
            with TestClient(create_app(self.store, env["MJOBS_MOCK_ORIGIN"], self.root,
                                       operation_mode="FIXTURE")) as client:
                response = client.post("/applications", json={
                    "profile_id": "fixture", "job_id": self.job_id,
                    "request_id": "all-sources-unproven-record-retention-148",
                    "route_mode": "ALL_DISTINCT",
                })
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"], "APPLICATION_CHANNEL_EVIDENCE_REQUIRED")
                readback = client.get(f"/profiles/fixture/applications/{application_id}")
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["state"], "CONFIRMED")
                self.assertEqual(readback.json()["route_id"], self.route_gh)
            self.assertEqual(blocked, [])
        with self.store.engine.connect() as connection:
            after = [dict(row) for row in connection.execute(select(m.applications)).mappings()]
            operations_after = [dict(row) for row in connection.execute(select(m.operations)).mappings()]
        self.assertEqual(after, before)
        self.assertEqual(operations_after, operations_before)
