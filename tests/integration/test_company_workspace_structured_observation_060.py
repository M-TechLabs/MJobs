"""Scoped readback for already-recorded structured employer observations."""
import copy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.audit_history import record_company_discovered
from services.company_discovery.sources import upsert_company_job_source
from services.company_discovery.monitoring import _snapshot as monitor_source_snapshot, source_version
from tests.integration.test_spine import PROFILE


class StructuredObservationWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-structured-observation-view-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.profile_version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "acme", "name": "Acme", "domain": "acme.example",
            })
            upsert(connection, m.companies, {
                "id": "outsider", "name": "Outside Co", "domain": "outside.example",
            })
            record_company_discovered(connection, "fixture", "acme")
        self.source = upsert_company_job_source(
            self.store, company_id="acme", provider="structured_html", tenant_identifier="acme",
            career_url="https://careers.example/acme", collection_strategy="PUBLIC_HTML",
            confidence=0.95, discovered_automatically=True, profile_id="fixture",
            last_validation="2026-12-14T10:00:00Z",
        )
        self.foreign_source = upsert_company_job_source(
            self.store, company_id="outsider", provider="structured_html", tenant_identifier="outside",
            career_url="https://outside.example/careers", collection_strategy="PUBLIC_HTML",
            confidence=0.95, discovered_automatically=True,
        )
        self.client = self._client(self.store)

    def _client(self, store):
        return TestClient(create_app(
            store, "http://127.0.0.1:8090", self.root, operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _seed_valid_observation(self):
        operation_id = "structured-discovery-operation"
        source_digest = "a" * 64
        with self.store.engine.begin() as connection:
            source_row = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source["id"])).mappings().one()
            snapshot = monitor_source_snapshot(source_row)
            upsert(connection, m.operations, {
                "id": operation_id, "kind": "COMPANY_DISCOVER", "entity_id": "acme",
                "params": {
                    "profile_id": "fixture", "monitoring_source_id": self.source["id"],
                    "monitoring_revision": 4, "monitoring_snapshot": snapshot,
                }, "state": "COMPLETED", "error": None, "completed_at": "2026-12-14T10:05:00Z",
                "cancel_requested": False, "updated_at": "2026-12-14T10:05:00Z",
                "attempt_count": 3,
            })
            upsert(connection, m.company_source_monitoring, {
                "id": "monitor-structured-source", "source_id": self.source["id"],
                "source_snapshot": snapshot,
                "authorization": "VERIFIED_DOMAIN", "domain_evidence": [], "revision": 4,
                "enabled": True, "rediscovery_operation_id": operation_id,
                "created_at": "2026-12-14T10:00:00Z", "updated_at": "2026-12-14T10:00:00Z",
            })
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == self.source["id"]).values(
                    last_validation="2026-12-14T10:05:00Z"))
            self._append_observation(connection, "observation-valid", source_digest=source_digest)
        return operation_id, source_digest, snapshot

    def _append_observation(self, connection, event_id, *, source_digest="a" * 64,
                            entity_id="acme", timestamp="2026-12-14T10:00:00Z", **changes):
        payload = {
            "kind": "STRUCTURED_HIRING_ORGANIZATION", "operation_id": "structured-discovery-operation",
            "operation_attempt": 3, "company_source_id": self.source["id"],
            "profile_id": "fixture", "profile_version": self.profile_version,
            "source_snapshot_sha256": source_digest,
            "origin": "https://careers.example", "posting_id": "job-42",
            "hiring_organization_name": " Acme ",
            "hiring_organization_url": "https://careers.example/employer?token=private",
            "date_posted": "2026-12-01",
            "raw_body": "private-raw-sentinel", "attributes": {"token": "private-attribute"},
        }
        payload.update(changes)
        upsert(connection, m.audit, {
            "id": event_id, "entity_id": entity_id,
            "action": "COMPANY_STRUCTURED_JOB_OBSERVED", "payload": payload,
            "timestamp": timestamp,
        })

    def test_structured_observation_readback_requires_current_binding_and_survives_reopen(self):
        _operation_id, source_digest, _snapshot = self._seed_valid_observation()
        with self.store.engine.begin() as connection:
            self._append_observation(connection, "observation-stale-profile",
                                     profile_version="stale-profile-version")
            self._append_observation(connection, "observation-foreign-source",
                                     company_source_id=self.foreign_source["id"])
            self._append_observation(connection, "observation-malformed-digest",
                                     source_snapshot_sha256="not-a-digest")
            self._append_observation(connection, "observation-unmatched-operation",
                                     operation_id="missing-operation")
            self._append_observation(connection, "observation-stale-attempt", operation_attempt=2)
            self._append_observation(connection, "observation-foreign-employer-url",
                                     hiring_organization_url="https://outside.example/employer")
            self._append_observation(connection, "observation-mismatched-employer",
                                     hiring_organization_name="Other Co")
            self._append_observation(connection, "observation-malformed-date",
                                     date_posted="not-a-literal-date")
            self._append_observation(connection, "observation-foreign-company", entity_id="outsider")

        with self.store.engine.connect() as connection:
            audit_before = connection.execute(select(m.audit.c.id)).all()
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        rows = [row for row in response.json()["discovery_evidence"]
                if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"]
        self.assertEqual([row["id"] for row in rows], ["observation-valid"])
        self.assertEqual(rows[0]["source_id"], self.source["id"])
        self.assertEqual(rows[0]["page_sha256"], source_digest)
        self.assertEqual(rows[0]["source_version"], source_version(_snapshot))
        self.assertEqual(rows[0]["origin"], "https://careers.example")
        self.assertEqual(rows[0]["hiring_organization_name"], "Acme")
        self.assertEqual(rows[0]["hiring_organization_url"], "https://careers.example/employer")
        self.assertEqual(rows[0]["date_posted"], "2026-12-01")
        self.assertNotIn("private-raw-sentinel", response.text)
        self.assertNotIn("private-attribute", response.text)
        self.assertNotIn("token=private", response.text)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id)).all(), audit_before)

        self.client.close()
        self.store.engine.dispose()
        self.client = self._client(self.store)
        reopened = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            [row["id"] for row in reopened.json()["discovery_evidence"]
             if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"],
            ["observation-valid"],
        )
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id)).all(), audit_before)

    def test_structured_observation_is_hidden_after_same_origin_source_version_change(self):
        self._seed_valid_observation()
        before = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(len([row for row in before.json()["discovery_evidence"]
                              if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"]), 1)

        with self.store.engine.begin() as connection:
            changed = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source["id"])).mappings().one()
            updated_snapshot = dict(monitor_source_snapshot(changed))
            updated_snapshot["career_url"] = "https://careers.example/acme/new"
            updated_snapshot["endpoint"] = "https://careers.example/acme/new"
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == self.source["id"]).values(
                    career_url=updated_snapshot["career_url"], endpoint=updated_snapshot["endpoint"]))
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source["id"]).values(
                    source_snapshot=updated_snapshot, revision=5))
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse([row for row in response.json()["discovery_evidence"]
                          if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"])

    def test_structured_observation_requires_completed_current_attempt(self):
        operation_id, _digest, _snapshot = self._seed_valid_observation()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                state="FAILED", error="SYNTHETIC_TERMINAL_FAILURE"))
        failed = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertFalse([row for row in failed.json()["discovery_evidence"]
                          if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                state="COMPLETED", error=None, attempt_count=4))
        retried = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertFalse([row for row in retried.json()["discovery_evidence"]
                          if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"])

    def test_workspace_omits_structured_observation_after_completed_at(self):
        self._seed_valid_observation()
        with self.store.engine.begin() as connection:
            self._append_observation(
                connection, "observation-after-completion", timestamp="2026-12-14T10:06:00Z",
            )
            self._append_observation(
                connection, "observation-malformed-timestamp", timestamp="not-a-timestamp",
            )
        response = self.client.get("/profiles/fixture/companies/acme/workspace")
        self.assertEqual(response.status_code, 200, response.text)
        rows = [row for row in response.json()["discovery_evidence"]
                if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"]
        self.assertEqual([row["id"] for row in rows], ["observation-valid"])


if __name__ == "__main__":
    unittest.main()
