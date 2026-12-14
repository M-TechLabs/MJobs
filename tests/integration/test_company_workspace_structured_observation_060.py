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

    def test_admitted_verified_rediscovery_projects_only_current_scoped_observation(self):
        import hashlib
        import json
        import os
        from unittest.mock import patch

        import httpx

        from services.company_discovery.domains import record_company_domain
        from services.company_discovery.monitoring import (
            _instant as monitor_instant,
            _snapshot as monitor_source_snapshot,
            source_version,
        )
        from services.company_discovery.public_client import PublicCompanyClient
        from services.company_discovery.public_resolution import resolve_public_company
        from services.discovery.search_profiles import save_search_profile
        from workers.tasks import execute_operation

        temp = tempfile.TemporaryDirectory(prefix="mjobs-connected-structured-readback-")
        root = Path(temp.name)
        database_url = f"sqlite:///{(root / 'connected.db').as_posix()}"
        store = Store(database_url)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(copy.deepcopy(PROFILE))
        profile_version = store.profile("fixture")["version"]
        save_search_profile(store, dict(
            id="connected-all-sources", profile_id="fixture", name="All sources",
            enabled=True, source_ids=[],
        ))
        candidates = [
            {"company_name": "Connected Example Systems",
             "company_website": "https://connected-employer.example/",
             "reason": "USER_ADDED_COMPANY", "role": "primary"},
            {"company_name": "Foreign Example Systems",
             "company_website": "https://foreign-employer.example/",
             "reason": "USER_ADDED_COMPANY", "role": "foreign"},
        ]
        prepared = []
        for candidate in candidates:
            resolved = resolve_public_company(store, candidate)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": resolved["company_id"], "name": resolved["name"], "domain": "",
                })
            host = httpx.URL(candidate["company_website"]).host
            record_company_domain(
                store, resolved["company_id"], host, "VERIFIED_EXISTING_DOMAIN",
                ["synthetic verified-domain fixture"],
            )
            prepared.append({**candidate, "resolved": resolved, "host": host})

        def posting(item):
            return {
                "@context": "https://schema.org", "@type": "JobPosting",
                "identifier": {"@type": "PropertyValue", "value": f"role-{item['role']}"},
                "title": f"{item['role'].title()} Synthetic Engineer",
                "url": f"https://{item['host']}/jobs/role-{item['role']}",
                "potentialAction": {"@type": "ApplyAction",
                                    "target": f"https://{item['host']}/apply/role-{item['role']}"},
                "description": "Synthetic Python engineering position.",
                "datePosted": "2026-12-01",
                "hiringOrganization": {
                    "@type": "Organization", "name": item["resolved"]["name"],
                    "url": f"https://{item['host']}/",
                    "publisherPrivateField": "private-fixture-secret",
                },
                "jobLocation": {"@type": "Place", "address": {
                    "@type": "PostalAddress", "addressLocality": "Remote",
                    "addressCountry": "US",
                }},
            }

        pages = {}
        for item in prepared:
            pages[(item["host"], "/robots.txt")] = "User-agent: *\nAllow: /"
            pages[(item["host"], "/")] = (
                f"<html>{item['resolved']['name']}<a rel='careers' href='/careers'>Careers</a></html>")
            pages[(item["host"], "/careers")] = (
                "<html><title>Careers</title><h1>Open jobs</h1><script "
                "type='application/ld+json'>" + json.dumps([posting(item)]) + "</script></html>")
        requested_urls = []

        def fetch(_client, url, _deadline):
            requested_urls.append(url)
            request = httpx.Request("GET", url)
            body = pages.get((request.url.host, request.url.path))
            if body is None:
                return httpx.Response(404, request=request)
            return httpx.Response(
                200, text=body, headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )

        env = {
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(root / "outputs"),
        }
        reopened = None
        try:
            with patch.dict(os.environ, env), patch.object(PublicCompanyClient, "_request_once", fetch):
                with TestClient(create_app(
                        store, "http://127.0.0.1:18799", root / "outputs",
                        redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")) as client:
                    admitted = []
                    for item in prepared:
                        response = client.post("/companies/discovery", json={
                            **{key: item[key] for key in (
                                "company_name", "company_website", "reason")},
                            "profile_id": "fixture",
                        })
                        self.assertEqual(response.status_code, 202, response.text)
                        initial_operation_id = response.json()["operation_id"]
                        initial = execute_operation(initial_operation_id)
                        self.assertEqual(initial["status"], "COMPLETED", initial)

                        listed = client.get("/company-sources/view", params={"profile_id": "fixture"})
                        self.assertEqual(listed.status_code, 200, listed.text)
                        source = next(row for row in listed.json()["company_sources"]
                                      if row["company_id"] == item["resolved"]["company_id"]
                                      and row["provider"] == "structured_html")
                        self.assertTrue(source["enabled"])
                        with store.engine.connect() as connection:
                            source_before = connection.execute(select(m.company_sources).where(
                                m.company_sources.c.id == source["id"])).mappings().one()
                        before_eligibility = {
                            key: source_before[key] for key in (
                                "enabled", "priority", "confidence", "identity_authorization",
                                "collection_strategy", "career_url",
                            )
                        }
                        reviewed = client.put(f"/company-sources/{source['id']}/monitoring", json={
                            "source_version": source["source_version"],
                            "revision": 0,
                            "poll_interval": 300,
                        })
                        self.assertEqual(reviewed.status_code, 200, reviewed.text)
                        revision = reviewed.json()["revision"]
                        queued = client.post(f"/company-sources/{source['id']}/rediscover", json={
                            "profile_id": "fixture", "source_version": source["source_version"],
                            "monitoring_revision": revision,
                            "request_id": f"connected-{item['role']}-rediscovery",
                        })
                        self.assertEqual(queued.status_code, 202, queued.text)
                        operation_id = queued.json()["operation_id"]
                        outcome = execute_operation(operation_id)
                        self.assertEqual(outcome["status"], "COMPLETED", outcome)
                        admitted.append({
                            **item, "source": source, "revision": revision,
                            "operation_id": operation_id,
                            "before_eligibility": before_eligibility,
                        })

            store.engine.dispose()
            reopened = Store(database_url)
            with patch.dict(os.environ, env), patch.object(PublicCompanyClient, "_request_once", fetch):
                with TestClient(create_app(
                        reopened, "http://127.0.0.1:18799", root / "outputs",
                        redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")) as client:
                    observations_by_role = {}
                    expected_projection_keys = {
                        "id", "kind", "timestamp", "source_id", "operation_id", "page_sha256",
                        "source_version", "origin", "posting_id", "hiring_organization_name",
                        "hiring_organization_url", "date_posted",
                    }
                    for item in admitted:
                        with reopened.engine.connect() as connection:
                            operation = connection.execute(select(m.operations).where(
                                m.operations.c.id == item["operation_id"])).mappings().one()
                            source_row = connection.execute(select(m.company_sources).where(
                                m.company_sources.c.id == item["source"]["id"])).mappings().one()
                            monitor = connection.execute(select(m.company_source_monitoring).where(
                                m.company_source_monitoring.c.source_id == item["source"]["id"]
                            )).mappings().one()
                            audit_rows = connection.execute(select(
                                m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
                            ).where(
                                m.audit.c.entity_id == item["resolved"]["company_id"],
                                m.audit.c.action == "COMPANY_STRUCTURED_JOB_OBSERVED",
                                m.audit.c.payload["operation_id"].as_string() == item["operation_id"],
                            )).mappings().all()
                            receipt = connection.execute(select(m.audit.c.id).where(
                                m.audit.c.entity_id == item["source"]["id"],
                                m.audit.c.action == "COMPANY_SOURCE_REDISCOVERY_REQUEST",
                                m.audit.c.payload["operation_id"].as_string() == item["operation_id"],
                            )).scalar_one_or_none()
                            source_ids_before_get = connection.execute(
                                select(m.audit.c.id).order_by(m.audit.c.id)).all()
                        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")
                        self.assertEqual(operation["entity_id"], item["resolved"]["company_id"])
                        self.assertEqual(operation["state"], "COMPLETED")
                        self.assertIsNone(operation["error"])
                        self.assertIsNotNone(operation["completed_at"])
                        self.assertIs(operation["cancel_requested"], False)
                        self.assertEqual(operation["params"]["profile_id"], "fixture")
                        self.assertEqual(operation["params"]["monitoring_source_id"], item["source"]["id"])
                        self.assertEqual(operation["params"]["monitoring_revision"], item["revision"])
                        self.assertEqual(operation["params"]["monitoring_snapshot"], monitor["source_snapshot"])
                        self.assertEqual(monitor["revision"], item["revision"])
                        self.assertEqual(monitor["rediscovery_operation_id"], operation["id"])
                        self.assertIs(monitor["enabled"], True)
                        self.assertEqual(monitor["authorization"], "VERIFIED_DOMAIN")
                        self.assertEqual(monitor["source_snapshot"], monitor_source_snapshot(source_row))
                        self.assertEqual(monitor["source_snapshot"], operation["params"]["monitoring_snapshot"])
                        self.assertEqual(len(audit_rows), 1)
                        self.assertIsNotNone(receipt)
                        event = audit_rows[0]
                        payload = event["payload"]
                        self.assertEqual(payload["operation_id"], operation["id"])
                        self.assertEqual(payload["operation_attempt"], operation["attempt_count"])
                        self.assertGreaterEqual(payload["operation_attempt"], 1)
                        self.assertEqual(payload["company_source_id"], item["source"]["id"])
                        self.assertEqual(payload["profile_id"], "fixture")
                        self.assertEqual(payload["profile_version"], profile_version)
                        self.assertEqual(payload["kind"], "STRUCTURED_HIRING_ORGANIZATION")
                        self.assertRegex(payload["source_snapshot_sha256"], r"^[0-9a-f]{64}$")
                        self.assertEqual(
                            payload["source_snapshot_sha256"],
                            hashlib.sha256(pages[(item["host"], "/careers")].encode("utf-8")).hexdigest(),
                        )
                        self.assertEqual(payload["origin"], f"https://{item['host']}")
                        self.assertEqual(payload["hiring_organization_name"], item["resolved"]["name"])
                        self.assertLessEqual(
                            monitor_instant(event["timestamp"]),
                            monitor_instant(operation["completed_at"]),
                        )
                        self.assertEqual(set(payload), {
                            "kind", "operation_id", "operation_attempt", "company_source_id",
                            "profile_id", "profile_version", "source_snapshot_sha256", "origin",
                            "posting_id", "hiring_organization_name", "hiring_organization_url",
                            "date_posted",
                        })
                        self.assertNotIn("private-fixture-secret", str(payload))
                        after_eligibility = {
                            key: source_row[key] for key in item["before_eligibility"]
                        }
                        self.assertEqual(after_eligibility, item["before_eligibility"])
                        self.assertEqual(source_version(source_row),
                                         item["source"]["source_version"])

                        workspace = client.get(
                            f"/profiles/fixture/companies/{item['resolved']['company_id']}/workspace")
                        self.assertEqual(workspace.status_code, 200, workspace.text)
                        rows = [row for row in workspace.json()["discovery_evidence"]
                                if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"]
                        self.assertEqual(len(rows), 1)
                        projection = rows[0]
                        self.assertEqual(set(projection), expected_projection_keys)
                        self.assertEqual(projection["id"], event["id"])
                        self.assertEqual(projection["source_id"], item["source"]["id"])
                        self.assertEqual(projection["operation_id"], operation["id"])
                        self.assertEqual(projection["page_sha256"], payload["source_snapshot_sha256"])
                        self.assertEqual(projection["source_version"], item["source"]["source_version"])
                        self.assertEqual(projection["origin"], payload["origin"])
                        self.assertEqual(projection["hiring_organization_name"], payload[
                            "hiring_organization_name"])
                        self.assertNotIn("private-fixture-secret", workspace.text)
                        self.assertNotIn("raw_structured_html", workspace.text)
                        with reopened.engine.connect() as connection:
                            self.assertEqual(connection.execute(
                                select(m.audit.c.id).order_by(m.audit.c.id)).all(), source_ids_before_get)
                        observations_by_role[item["role"]] = (operation["id"], item["source"]["id"])

                    primary = next(item for item in admitted if item["role"] == "primary")
                    foreign = next(item for item in admitted if item["role"] == "foreign")
                    primary_workspace = client.get(
                        f"/profiles/fixture/companies/{primary['resolved']['company_id']}/workspace")
                    primary_rows = [row for row in primary_workspace.json()["discovery_evidence"]
                                    if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"]
                    self.assertEqual([row["operation_id"] for row in primary_rows], [
                        observations_by_role["primary"][0],
                    ])
                    self.assertNotIn(observations_by_role["foreign"][0],
                                     {row["operation_id"] for row in primary_rows})

                    listed = client.get("/company-sources/view", params={"profile_id": "fixture"})
                    primary_source = next(row for row in listed.json()["company_sources"]
                                          if row["id"] == primary["source"]["id"])
                    stale_revision = client.put(
                        f"/company-sources/{primary_source['id']}/monitoring", json={
                            "source_version": primary_source["source_version"],
                            "revision": primary["revision"], "poll_interval": 600,
                        })
                    self.assertEqual(stale_revision.status_code, 200, stale_revision.text)
                    self.assertEqual(stale_revision.json()["revision"], primary["revision"] + 1)
                    stale_workspace = client.get(
                        f"/profiles/fixture/companies/{primary['resolved']['company_id']}/workspace")
                    self.assertEqual(stale_workspace.status_code, 200, stale_workspace.text)
                    self.assertFalse([row for row in stale_workspace.json()["discovery_evidence"]
                                      if row["kind"] == "COMPANY_STRUCTURED_JOB_OBSERVED"])
            self.assertTrue(requested_urls)
            self.assertTrue(all(httpx.URL(url).host in {item["host"] for item in prepared}
                                for url in requested_urls))
        finally:
            if reopened is not None:
                reopened.engine.dispose()
            store.engine.dispose()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
