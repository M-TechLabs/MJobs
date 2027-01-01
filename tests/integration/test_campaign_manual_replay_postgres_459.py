"""Guarded PostgreSQL witness for #459 manual campaign request identity.

The PostgreSQL body requires an explicitly disposable loopback mjobs_test
database and is skipped with NOT_RUN unless MJOBS_TEST_POSTGRES_URL is set.
It uses an isolated schema, the real mounted API and durable outbox, and no
production hooks or sleep-based race ordering.
"""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from apps.api.main import create_app
from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
PROFILE_ID = "fixture"
CAMPAIGN_ID = "campaign-replay-pg"
SOURCE_ID = "campaign-replay-pg-source"
SCHEMA_PREFIX = "mjobs_campaign_replay_pg_"


def _scoped_postgres_url(base, schema, application_name):
    scoped = base.update_query_dict({
        "options": (
            "-csearch_path=" + schema
            + " -clock_timeout=10000 -cstatement_timeout=30000"
        ),
    })
    return scoped.update_query_dict({"application_name": application_name})


def _snapshot(search_profile):
    return {
        key: search_profile[key]
        for key in ("id", "name", "criteria", "source_ids", "updated_at")
    }


@unittest.skipUnless(
    POSTGRES_URL,
    "NOT_RUN: disposable loopback MJOBS_TEST_POSTGRES_URL absent",
)
class CampaignManualReplayPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        self.url = disposable_url(POSTGRES_URL)
        self.schema = SCHEMA_PREFIX + uuid4().hex
        self.admin = create_engine(
            self.url, connect_args={"connect_timeout": 5}, hide_parameters=True,
        )
        self.addCleanup(self.cleanup_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        self.database_url = self._scoped_url("mjobs-campaign-replay-pg-setup")
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(Config("alembic.ini"), "head")
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.source = configure_source(
            self.store, SOURCE_ID, jitter_seconds=0,
        )
        self.directory = TemporaryDirectory(prefix="mjobs-campaign-replay-pg-")
        self.addCleanup(self.directory.cleanup)
        self.app = create_app(
            self.store, "http://127.0.0.1:1", Path(self.directory.name),
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )

    def cleanup_schema(self):
        try:
            if (not self.schema.startswith(SCHEMA_PREFIX)
                    or len(self.schema) != len(SCHEMA_PREFIX) + 32
                    or any(c not in "0123456789abcdef"
                           for c in self.schema[len(SCHEMA_PREFIX):])):
                raise ValueError("Unexpected disposable schema identifier")
            with self.admin.begin() as connection:
                connection.execute(
                    text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'),
                )
        finally:
            self.admin.dispose()

    def _scoped_url(self, application_name):
        return _scoped_postgres_url(
            self.url, self.schema, application_name,
        ).render_as_string(hide_password=False)

    def _create_campaign(self, client, *, identifier=CAMPAIGN_ID,
                         criteria=None):
        payload = {
            "id": identifier,
            "profile_id": PROFILE_ID,
            "name": "Synthetic campaign",
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "source_ids": [self.source],
            "campaign_configuration": {
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
            },
        }
        if criteria is not None:
            payload.update(criteria)
        response = client.put("/search-profiles", json=payload)
        self.assertEqual(response.status_code, 200, response.text)

    def _discover_rows(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(
                m.operations.c.id, m.operations.c.params,
            ).where(
                m.operations.c.kind == "DISCOVER",
            ).order_by(m.operations.c.id)).mappings().all()
        return [dict(row) for row in rows]

    def test_concurrent_retries_after_profile_edit_retain_original_operation(self):
        with TestClient(self.app) as client:
            created = client.put("/profiles", json=PROFILE)
            self.assertEqual(created.status_code, 200, created.text)
            self._create_campaign(client)
            payload = {
                "profile_id": PROFILE_ID,
                "request_id": "pg-manual-replay-01",
                "search_profile_id": CAMPAIGN_ID,
            }
            first = client.post(f"/sources/{self.source}/collect", json=payload)
            self.assertEqual(first.status_code, 202, first.text)
            first_id = first.json()["operation_id"]
            with self.store.engine.connect() as connection:
                original = connection.execute(select(
                    m.operations.c.params,
                ).where(
                    m.operations.c.id == first_id,
                )).scalar_one()
            changed = client.put("/profiles", json={
                **PROFILE,
                "name": "Updated synthetic profile",
                "expected_version": created.json()["version"],
            })
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertNotEqual(
                changed.json()["version"], created.json()["version"],
            )
            campaign_edited = client.put("/search-profiles", json={
                "id": CAMPAIGN_ID,
                "profile_id": PROFILE_ID,
                "name": "Edited synthetic campaign",
                "include_titles": ["Senior Systems Engineer"],
                "campaign_configuration": {
                    "document_policy": {
                        "mode": "USER_REQUESTED_REVIEWED_DRAFTS",
                    },
                },
            })
            self.assertEqual(
                campaign_edited.status_code, 200, campaign_edited.text,
            )
            current = client.get(f"/search-profiles/{CAMPAIGN_ID}").json()
            self.assertNotEqual(
                current["criteria"]["campaign_configuration"][
                    "configuration_version"],
                original["campaign_snapshot"]["criteria"][
                    "campaign_configuration"]["configuration_version"],
            )

        barrier = Barrier(4, timeout=15)

        def replay():
            with TestClient(self.app) as client:
                barrier.wait()
                response = client.post(
                    f"/sources/{self.source}/collect", json=payload,
                )
                return response.status_code, response.json()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [
                future.result(timeout=30)
                for future in [pool.submit(replay) for _ in range(4)]
            ]
        for status, body in results:
            self.assertEqual(status, 202, body)
            self.assertEqual(body, {
                "operation_id": first_id, "state": "QUEUED",
            })

        rows = self._discover_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first_id)
        self.assertEqual(rows[0]["params"], original)

    def test_concurrent_first_api_requests_with_same_request_id_create_one(self):
        with TestClient(self.app) as client:
            created = client.put("/profiles", json=PROFILE)
            self.assertEqual(created.status_code, 200, created.text)
            self._create_campaign(client, identifier="campaign-first-pg")
        payload = {
            "profile_id": PROFILE_ID,
            "request_id": "pg-first-api-01",
            "search_profile_id": "campaign-first-pg",
        }
        barrier = Barrier(4, timeout=15)

        def admit():
            with TestClient(self.app) as client:
                barrier.wait()
                response = client.post(
                    f"/sources/{self.source}/collect", json=payload,
                )
                return response.status_code, response.json()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [
                future.result(timeout=30)
                for future in [pool.submit(admit) for _ in range(4)]
            ]
        for status, body in results:
            self.assertEqual(status, 202, body)
            self.assertEqual(body["state"], "QUEUED")
        identifiers = {body["operation_id"] for _, body in results}
        self.assertEqual(len(identifiers), 1)

        rows = self._discover_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], identifiers.pop())
        self.assertEqual(rows[0]["params"]["request_id"], "pg-first-api-01")
        self.assertEqual(
            rows[0]["params"]["search_profile_id"], "campaign-first-pg",
        )

    def test_concurrent_first_admissions_with_different_snapshots_keep_one(self):
        self.store.save_profile(dict(PROFILE))
        campaign = {
            "id": "campaign-race-pg", "profile_id": PROFILE_ID,
            "name": "Race campaign", "enabled": True,
            "include_titles": ["Systems Engineer"],
            "source_ids": [self.source],
            "campaign_configuration": {
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                "limits": {"daily": 5},
            },
        }
        save_search_profile(self.store, dict(campaign))
        before = get_search_profile(self.store, "campaign-race-pg")
        snapshot_before = _snapshot(before)
        edited = {
            **campaign,
            "name": "Edited race campaign",
            "include_titles": ["Senior Systems Engineer"],
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "limits": {"daily": 5},
            },
        }
        save_search_profile(self.store, edited)
        after = get_search_profile(self.store, "campaign-race-pg")
        snapshot_after = _snapshot(after)
        self.assertNotEqual(
            snapshot_before["criteria"]["campaign_configuration"][
                "configuration_version"],
            snapshot_after["criteria"]["campaign_configuration"][
                "configuration_version"],
        )
        old_params = {
            "source_id": self.source,
            "profile_version": "profile-before-edit",
            "request_id": "pg-first-race-01",
            "search_profile_id": "campaign-race-pg",
            "campaign_snapshot": snapshot_before,
        }
        new_params = {
            "source_id": self.source,
            "profile_version": "profile-after-edit",
            "request_id": "pg-first-race-01",
            "search_profile_id": "campaign-race-pg",
            "campaign_snapshot": snapshot_after,
        }
        barrier = Barrier(2, timeout=15)

        def admit(params):
            barrier.wait()
            return enqueue_operation(
                self.store, "DISCOVER", PROFILE_ID, dict(params),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            identifiers = [
                future.result(timeout=30)
                for future in [
                    pool.submit(admit, old_params),
                    pool.submit(admit, new_params),
                ]
            ]
        self.assertEqual(identifiers[0], identifiers[1])

        rows = self._discover_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], identifiers[0])
        self.assertIn(rows[0]["params"], (old_params, new_params))


if __name__ == "__main__":
    unittest.main()
