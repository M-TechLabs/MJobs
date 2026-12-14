"""Profile-owned discovery analytics follows the durable source import path."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_spine import PROFILE


POSTING = {
    "id": 156001,
    "url": "https://remotive.com/remote-jobs/software-dev/synthetic-python-engineer-156001",
    "title": "Synthetic Python Engineer",
    "company_name": "Synthetic Analytics Systems",
    "company_logo": "",
    "category": "Software Development",
    "tags": ["python", "sql", "api"],
    "job_type": "full_time",
    "publication_date": "2026-12-13T12:00:00",
    "candidate_required_location": "USA Only",
    "salary": "",
    "description": "Build synthetic services using Python and SQL.",
}


class DiscoveryAnalytics156Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-discovery-analytics-156-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "analytics.sqlite"
        self.database_url = f"sqlite:///{self.database.as_posix()}"
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({**deepcopy(PROFILE), "id": "other-profile",
                                 "name": "Other Profile", "email": "other@example.invalid"})
        self.source_id = configure_source(self.store, "default", provider="remotive")
        self.before_response = None

    def _transport(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(str(request.url), "https://remotive.com/api/remote-jobs")
        if self.before_response:
            self.before_response()
        return httpx.Response(200, json={"jobs": [POSTING, dict(POSTING)]})

    def _collect(self, profile_id="fixture"):
        return collect_source(self.store, self.source_id, profile_id,
                              transport=httpx.MockTransport(self._transport))

    def _analytics(self, store=None):
        store = store or self.store
        with TestClient(create_app(store, "http://127.0.0.1:1", self.root,
                                   operation_mode="FIXTURE")) as client:
            response = client.get("/profiles/fixture/analytics?days=90")
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

    def _discovery_audit_rows(self, profile_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == "JOB_DISCOVERED")).mappings().all()

    def test_source_import_publishes_current_profile_discoveries_once_and_reopens(self):
        first = self._collect()
        self.assertEqual(first["jobs_seen"], 2)
        self.assertEqual(first["posting_activity"]["new"], 1)
        self.assertEqual(first["posting_activity"]["unchanged"], 1)
        job_id = self.store.jobs("fixture")[0]["id"]

        rows = self._discovery_audit_rows("fixture")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["payload"]["job_id"], job_id)
        self.assertEqual(set(rows[0]["payload"]), {"job_id", "subject_snapshot"})
        current_profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            current_match = connection.execute(select(m.matches.c.id).where(
                m.matches.c.profile_id == "fixture",
                m.matches.c.profile_version == current_profile["version"],
                m.matches.c.job_id == job_id)).scalar_one_or_none()
        self.assertIsNotNone(current_match)
        self.assertEqual(self._discovery_audit_rows("other-profile"), [])
        report = self._analytics()
        self.assertEqual(report["jobs"]["total"], 1)

        # Replaying an exact duplicate batch and resolving the same canonical job
        # must retain the same once-per-profile/job audit identity.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(last_attempt=None))
        replay = self._collect()
        self.assertEqual(replay["posting_activity"]["new"], 0)
        self.assertEqual(replay["posting_activity"]["unchanged"], 2)
        self.assertEqual(len(self._discovery_audit_rows("fixture")), 1)

        self.store.engine.dispose()
        reopened = Store(self.database_url)
        try:
            report = self._analytics(reopened)
            self.assertEqual(report["jobs"]["total"], 1)
            with reopened.engine.connect() as connection:
                rows = connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                    m.audit.c.entity_id == "fixture",
                    m.audit.c.action == "JOB_DISCOVERED")).mappings().all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["job_id"], job_id)
        finally:
            reopened.engine.dispose()

    def test_stale_foreign_unmatched_and_rolled_back_imports_publish_no_discovery(self):
        # Change the profile during the synthetic HTTP fetch, after the
        # collector captured its profile snapshot but before it resolves rows.
        old_profile = self.store.profile("fixture")

        def advance_profile_during_fetch():
            current = self.store.profile("fixture")
            updated = {**current, "facts": [*current["facts"], {
                "id": "new-fact", "text": "Rust", "kind": "skill",
                "source": "fictional-test-profile", "verified": True,
                "user_approved": True, "confidence": 100,
            }]}
            self.store.save_profile(updated, expected_version=current["version"],
                                    require_expected_version=True)

        self.before_response = advance_profile_during_fetch
        self._collect(profile_id="fixture")
        self.before_response = None
        current = self.store.profile("fixture")
        self.assertNotEqual(old_profile["version"], current["version"])
        # A stale caller may retain an old match snapshot, but it cannot emit a
        # current-profile discovery event or inflate the profile analytics.
        self.assertEqual(self._discovery_audit_rows("fixture"), [])
        self.assertEqual(self._analytics()["jobs"]["total"], 0)

        # A different valid profile owns its own event; a subsequent unscoped
        # source refresh cannot leak that discovery into the fixture profile.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(last_attempt=None))
        self._collect(profile_id="other-profile")
        self.assertEqual(self._discovery_audit_rows("fixture"), [])
        self.assertEqual(len(self._discovery_audit_rows("other-profile")), 1)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(last_attempt=None))
        self._collect(profile_id=None)
        self.assertEqual(len(self._discovery_audit_rows("other-profile")), 1)

        # Force failure after source resolution has attempted to publish the
        # event. The collector transaction must roll it back with the import.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(last_attempt=None))
        with patch("services.discovery.sources.collect.record_discovery_requests",
                   side_effect=RuntimeError("synthetic post-resolution abort")):
            with self.assertRaisesRegex(RuntimeError, "synthetic post-resolution abort"):
                self._collect(profile_id="fixture")
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        try:
            with reopened.engine.connect() as connection:
                rows = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == "fixture",
                    m.audit.c.action == "JOB_DISCOVERED")).all()
            self.assertEqual(rows, [])
            report = self._analytics(reopened)
            self.assertEqual(report["jobs"]["total"], 0)
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
