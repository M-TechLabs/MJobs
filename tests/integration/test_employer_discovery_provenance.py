"""MJ-REQ-079: Employer discovery provenance, origin, and redaction across restart."""
from copy import deepcopy
from contextlib import ExitStack
import html
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import event as sqlalchemy_event, select, update
from sqlalchemy.dialects import sqlite as sqlite_dialect

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.company_discovery import sources
from services.company_discovery.aggregator_bootstrap import canonical_digest, normalized_projection
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.requests import approve_discovery_request, list_discovery_requests
from services.company_discovery.triggers import queue_company_discovery
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import Greenhouse
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE
from services.audit_history import record_company_discovered
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


from tests.integration.verified_company_fixture import confirmed_company_name
def persist_aggregator_origin_fixture(store, profile_id="fixture"):
    """Seed the durable read-side lineage used by integration and browser tests."""
    collector_id = configure_source(store, "default", provider="remotive")
    payload = deepcopy(RAW_REMOTIVE_PAYLOAD)
    payload["jobs"] = [deepcopy(payload["jobs"][0])]
    collect_source(store, collector_id, profile_id, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)))
    with store.engine.connect() as connection:
        request = dict(connection.execute(select(m.company_discovery_requests).select_from(
            m.company_discovery_requests.join(m.company_sources,
                m.company_sources.c.id == m.company_discovery_requests.c.company_source_id)).where(
                    m.company_discovery_requests.c.profile_id == profile_id,
                    m.company_sources.c.collector_source_id == collector_id,
                    m.company_sources.c.provider == "remotive")).mappings().one())
        candidate = dict(connection.execute(select(m.posting_value_candidates).where(
            m.posting_value_candidates.c.id == request["candidate_id"])).mappings().one())
        origin_raw = connection.execute(select(m.posting_snapshots.c.raw).where(
            m.posting_snapshots.c.id == candidate["posting_snapshot_id"])).scalar_one()
    revision = request["revision"] + 1
    origin_source_snapshot_sha256 = canonical_digest(request["source_snapshot"])
    normalized = dict(candidate["normalized"], application_url=candidate["application_url"])
    origin_normalized_sha256 = canonical_digest(normalized_projection(normalized))
    origin_raw_sha256 = canonical_digest(origin_raw)
    learned_collector_id = configure_source(store, "example", provider="greenhouse")
    learned = sources.upsert_company_job_source(store,
        company_id=request["company_id"], provider="greenhouse", tenant_identifier="example",
        career_url="https://employer.example/careers",
        public_api_url="https://boards-api.greenhouse.io/v1/boards/example/jobs",
        collection_strategy="API", confidence=0.99, discovered_automatically=True)
    params = {
        "discovery_request_id": request["id"],
        "discovery_request_revision": revision,
        "profile_id": profile_id,
        "profile_version": request["profile_version"],
    }
    with store.engine.begin() as connection:
        connection.execute(update(m.company_sources).where(m.company_sources.c.id == learned["id"])
            .values(collector_source_id=learned_collector_id))
        operation_id = enqueue_operation(None, "COMPANY_DISCOVER", request["company_id"], params,
            connection=connection)
        connection.execute(update(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == request["id"]).values(
                operation_id=operation_id, authorization="AGGREGATOR_BOOTSTRAP_VERIFIED",
                revision=revision, state="QUEUED"))
        store._audit(connection, request["id"], "COMPANY_DISCOVERY_REQUEST_AUTHORIZED", {
            "operation_id": operation_id, "authorization": "AGGREGATOR_BOOTSTRAP_PENDING",
            "new_revision": revision,
        })
        record_company_discovered(connection, profile_id, request["company_id"])
        store._audit(connection, request["company_id"], "COMPANY_SOURCE_DISCOVERED", {
            "company_source_id": learned["id"], "provider": "greenhouse", "tenant": "example",
            "discovery_request_id": request["id"], "discovery_operation_id": operation_id,
        })
        origin_audit = connection.execute(select(m.audit).where(
            m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            m.audit.c.payload["company_source_id"].as_string() == learned["id"])).mappings().one()
        verified = connection.execute(select(m.audit).where(
            m.audit.c.entity_id == request["id"],
            m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED")).mappings().one_or_none()
        if verified is None:
            # This fixture represents the durable verifier receipt/audit binding
            # without invoking the external discovery worker.
            store._audit(connection, request["id"], "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED", {
                "revision": revision, "candidate_id": request["candidate_id"],
                "source_snapshot_sha256": origin_source_snapshot_sha256,
                "source_policy_sha256": "b" * 64, "raw_sha256": origin_raw_sha256,
                "normalized_sha256": origin_normalized_sha256, "receipt_sha256": "e" * 64,
            })
    return {
        "learned": learned,
        "request": request,
        "operation_id": operation_id,
        "candidate_id": request["candidate_id"],
        "origin_job_id": str(payload["jobs"][0]["id"]),
        "source_audit_id": origin_audit["id"],
        "source_audit_payload": dict(origin_audit["payload"]),
    }


class EmployerDiscoveryProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'provenance.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(PROFILE))
        save_search_profile(self.store, {
            "id": "all-sources",
            "profile_id": "fixture",
            "name": "All employers",
            "enabled": True,
            "source_ids": [],
        })
        self.env = {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_origin_lineage_sql_is_batched_below_sqlite_limits(self):
        source_row = {"id": "source", "company_id": "company"}
        contexts = []
        for index in range(130):
            request_id = f"request-{index:03d}"
            operation_id = f"operation-{index:03d}"
            event = {
                "id": f"event-{index:03d}",
                "action": "COMPANY_SOURCE_DISCOVERED",
                "entity_id": "company",
                "payload": {
                    "company_source_id": "source",
                    "discovery_request_id": request_id,
                    "discovery_operation_id": operation_id,
                },
            }
            contexts.append((event, source_row, True))
        batches = [contexts[offset:offset + 64] for offset in range(0, len(contexts), 64)]

        class Rows:
            def __init__(self, rows):
                self.rows = rows

            def mappings(self):
                return self

            def all(self):
                return self.rows

            def __iter__(self):
                return iter(self.rows)

        class RecordingConnection:
            def __init__(self):
                self.statements = []

            def execute(self, statement):
                compiled = statement.compile(dialect=sqlite_dialect.dialect())
                self.statements.append((compiled.string, len(compiled.params)))
                batch_index, phase = divmod(len(self.statements) - 1, 5)
                batch = batches[batch_index]
                if phase == 0:
                    rows = [{"id": item[0]["payload"]["discovery_request_id"],
                        "company_id": "company", "profile_id": "fixture",
                        "profile_version": "version"} for item in batch]
                elif phase == 1:
                    rows = [{"id": item[0]["payload"]["discovery_operation_id"],
                        "kind": "COMPANY_DISCOVER", "entity_id": "company",
                        "params": {
                            "discovery_request_id": item[0]["payload"]["discovery_request_id"],
                            "discovery_request_revision": 1, "profile_id": "fixture",
                            "profile_version": "version",
                        }} for item in batch]
                elif phase == 2:
                    rows = [{"entity_id": item[0]["payload"]["discovery_request_id"],
                        "payload": {
                            "operation_id": item[0]["payload"]["discovery_operation_id"],
                            "authorization": "AGGREGATOR_BOOTSTRAP_PENDING", "new_revision": 1,
                        }} for item in batch]
                elif phase == 3:
                    rows = [{"entity_id": item[0]["payload"]["discovery_request_id"],
                        "payload": {"revision": 1, "candidate_id": f"candidate-{index:03d}"}}
                        for index, item in enumerate(batch, start=batch_index * 64)]
                else:
                    rows = []
                return Rows(rows)

        connection = RecordingConnection()
        projected = sources._project_discovered_origins(connection, contexts, "fixture")
        self.assertEqual(projected, {})
        self.assertEqual(len(connection.statements), 15)
        self.assertLessEqual(max(bind_count for _, bind_count in connection.statements), 512)
        self.assertLessEqual(max(sql.count(" OR ") for sql, _ in connection.statements), 63)

    def _reopen_and_read_view(self, *, profile_id=None):
        reopened = Store(self.url)
        try:
            app = create_app(
                reopened,
                "http://127.0.0.1:18799",
                self.root / "outputs",
                redis_url="redis://127.0.0.1:1/0",
                operation_mode="PERSONAL",
            )
            params = {"profile_id": profile_id} if profile_id is not None else None
            with patch.dict(os.environ, self.env), TestClient(app) as client:
                response = client.get("/company-sources/view", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()["company_sources"]
        finally:
            reopened.engine.dispose()

    def test_enrolled_greenhouse_source_persists_origin_and_evidence_across_restart(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "canonical-employer",
                "name": "Example Systems",
                "domain": "",
            })
        record_company_domain(
            self.store,
            "canonical-employer",
            "employer.example",
            "FIRST_PARTY_JOB_LINK",
            ["verified original posting"],
        )
        candidate = {
            "company_name": "Untrusted display name",
            "company_website": "https://employer.example/",
        }
        pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<a rel="careers" href="/careers">Careers</a>',
            "/careers": '<script src="https://boards.greenhouse.io/embed/job_board/js?for=example"></script>',
        }
        jobs = [{
            "id": 101,
            "title": "Python Engineer",
            "content": "<p>Python remote role</p>",
            "location": {"name": "Remote"},
            "absolute_url": "https://job-boards.greenhouse.io/example/jobs/101",
        }]

        def fetch_page(client, url, deadline):
            request = httpx.Request("GET", url)
            if request.url.path not in pages:
                return httpx.Response(404, request=request)
            return httpx.Response(200, text=pages[request.url.path], request=request)

        def fetch_board(adapter, suffix, params=None):
            return {"name": "Provider display name"} if not suffix else {"jobs": jobs}

        queued = queue_company_discovery(
            self.store,
            candidate,
            "USER_ADDED_COMPANY",
            profile_id="fixture",
            public=True,
        )
        self.assertEqual(queued["status"], "QUEUED", queued)
        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", fetch_page), \
                patch.object(Greenhouse, "_get", fetch_board):
            result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)

        self.store.engine.dispose()
        rows = self._reopen_and_read_view(profile_id="fixture")
        self.assertEqual(len(rows), 1)
        row = rows[0]

        self.assertEqual(row["origin"], "AUTO_DISCOVERED")
        self.assertTrue(row["discovered_automatically"])
        self.assertEqual(row["official_domain"], "employer.example")
        self.assertEqual(row["career_url"], "https://employer.example/careers")
        self.assertEqual(row["provider"], "greenhouse")
        self.assertEqual(row["tenant"], "example")
        self.assertEqual(row["confidence"], 0.99)
        self.assertEqual(row["status"], "ENABLED")

        provenance = row["provenance"]
        self.assertEqual(provenance["domain_method"], "FIRST_PARTY_JOB_LINK")
        self.assertFalse(provenance["domain_candidates_ambiguous"])
        self.assertTrue(provenance["source_linked_history_available"])
        self.assertIn(
            "Verified official career page: https://employer.example/careers",
            provenance["tenant_evidence"],
        )
        self.assertIn("Public greenhouse board: example", provenance["tenant_evidence"])

        discovered = next(
            event for event in provenance["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        )
        self.assertEqual(discovered["details"]["discovery_method"], "VERIFIED_OFFICIAL_ATS_BOARD")
        self.assertEqual(discovered["details"]["provider"], "greenhouse")
        self.assertEqual(discovered["details"]["tenant"], "example")
        self.assertEqual(discovered["details"]["careers_url"], "https://employer.example/careers")
        self.assertEqual(
            discovered["details"]["endpoint"],
            "https://boards-api.greenhouse.io/v1/boards/example/jobs",
        )

    def test_reviewed_enrollment_without_verified_domain_reopens_honestly(self):
        collector = configure_source(self.store, "default", provider="remotive")
        payload = dict(RAW_REMOTIVE_PAYLOAD, jobs=[RAW_REMOTIVE_PAYLOAD["jobs"][0]])
        origin_job_id = str(RAW_REMOTIVE_PAYLOAD["jobs"][0]["id"])
        collect_source(
            self.store,
            collector,
            "fixture",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        )
        request = list_discovery_requests(self.store)[0]
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]
            )).mappings().one()
            upsert(connection, m.routes, {
                "id": "reviewed-employer-original-route",
                "job_id": row["trigger_job_id"],
                "company_id": row["company_id"],
                "provider": "greenhouse",
                "tenant": "reviewed",
                "requisition": "101",
                "url": "https://job-boards.greenhouse.io/reviewed/jobs/101",
            })

        pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<a rel="careers" href="/careers">Careers</a>',
            "/careers": '<a href="https://job-boards.greenhouse.io/reviewed">Open jobs</a>',
        }
        jobs = [{
            "id": 101,
            "title": "Python Engineer",
            "content": "<p>Python remote role</p>",
            "location": {"name": "Remote"},
            "absolute_url": "https://job-boards.greenhouse.io/reviewed/jobs/101",
        }]

        def fetch_page(client, url, deadline):
            req = httpx.Request("GET", url)
            return httpx.Response(
                200 if req.url.path in pages else 404,
                text=pages.get(req.url.path, ""),
                request=req,
            )

        def fetch_board(adapter, suffix, params=None):
            return {"name": "Different provider display name"} if not suffix else {"jobs": jobs}

        queued = approve_discovery_request(
            self.store,
            request["id"],
            "https://employer.example/",
            request["revision"],
            confirm_company_identity=True, confirmed_company_name=confirmed_company_name(self.store, request),
        )
        with patch.dict(os.environ, self.env), \
                patch.object(PublicCompanyClient, "_request_once", fetch_page), \
                patch.object(Greenhouse, "_get", fetch_board):
            result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)

        self.store.engine.dispose()
        rows = self._reopen_and_read_view(profile_id="fixture")
        source_view = next(row for row in rows if row["tenant"] == "reviewed")

        self.assertEqual(source_view["origin"], "AUTO_DISCOVERED")
        self.assertIsNone(source_view["official_domain"])
        self.assertEqual(source_view["career_url"], "https://employer.example/careers")
        self.assertEqual(source_view["provider"], "greenhouse")
        self.assertEqual(source_view["confidence"], 0.99)
        self.assertIsNone(source_view["provenance"]["domain_method"])
        self.assertFalse(source_view["provenance"]["domain_candidates_ambiguous"])
        self.assertTrue(source_view["provenance"]["source_linked_history_available"])
        self.assertIn(
            "User-confirmed employer career page: https://employer.example/careers",
            source_view["provenance"]["tenant_evidence"],
        )
        discovered = next(
            event for event in source_view["provenance"]["events"]
            if event["action"] == "COMPANY_SOURCE_DISCOVERED"
        )
        self.assertEqual(discovered["details"]["discovery_method"], "USER_CONFIRMED_ATS_BOARD")
        self.assertEqual(discovered["details"]["discovered_from"], {
            "origin_label": "Remotive",
            "job_id": origin_job_id,
        })

        # The same reviewed evidence must stay unknown outside the owning
        # profile and outside a profile-scoped readback.
        def reviewed_event(profile_id="fixture"):
            rows = self._reopen_and_read_view(profile_id=profile_id)
            view = next(row for row in rows if row["tenant"] == "reviewed")
            return next(event for event in view["provenance"]["events"]
                        if event["action"] == "COMPANY_SOURCE_DISCOVERED")

        self.assertNotIn("discovered_from", reviewed_event(None)["details"])
        other_profile = deepcopy(PROFILE)
        other_profile["id"] = "other-reviewed"
        self.store.save_profile(other_profile)
        self.assertNotIn("discovered_from", reviewed_event("other-reviewed")["details"])

        with self.store.engine.connect() as connection:
            source_audit = dict(connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string() == source_view["id"])).mappings().one())
            request_id = source_audit["payload"]["discovery_request_id"]
            request_row = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one())
            candidate_id = request_row["candidate_id"]
            authorization = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request_id,
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
                m.audit.c.payload["authorization"].as_string() == "USER_CONFIRMED_DOMAIN",
            )).mappings().one())
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == request_row["operation_id"])).mappings().one())

        def with_audit_payload(payload):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.audit).where(
                    m.audit.c.id == source_audit["id"]).values(payload=payload))
            try:
                return reviewed_event()
            finally:
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == source_audit["id"]).values(payload=source_audit["payload"]))

        # Legacy unlinked history and a changed request authorization fail
        # closed instead of borrowing an unrelated request.
        legacy_payload = dict(source_audit["payload"])
        legacy_payload.pop("discovery_request_id", None)
        legacy_payload.pop("discovery_operation_id", None)
        self.assertNotIn("discovered_from", with_audit_payload(legacy_payload)["details"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id).values(authorization="VERIFIED_DOMAIN"))
        try:
            self.assertNotIn("discovered_from", reviewed_event()["details"])
        finally:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id).values(
                        authorization=request_row["authorization"]))

        # A foreign candidate source binding is unknown.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(
                    company_source_id=source_view["id"]))
        try:
            self.assertNotIn("discovered_from", reviewed_event()["details"])
        finally:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.id == candidate_id).values(
                        company_source_id=request_row["company_source_id"]))

        # A malformed captured profile version fails the operation binding.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation["id"])
                .values(params=dict(operation["params"], profile_version="mismatched-captured-version")))
        try:
            self.assertNotIn("discovered_from", reviewed_event()["details"])
        finally:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(m.operations.c.id == operation["id"])
                    .values(params=operation["params"]))

        # Duplicate authorization receipts are ambiguous and refuse the label.
        with self.store.engine.connect() as connection:
            existing_authorization_ids = set(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == request_id,
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED")).scalars())
        with self.store.engine.begin() as connection:
            self.store._audit(connection, request_id, "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
                              dict(authorization["payload"]))
        try:
            self.assertNotIn("discovered_from", reviewed_event()["details"])
        finally:
            with self.store.engine.begin() as connection:
                duplicate_ids = set(connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == request_id,
                    m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED")).scalars()) \
                    - existing_authorization_ids
                for duplicate_id in duplicate_ids:
                    connection.execute(m.audit.delete().where(m.audit.c.id == duplicate_id))

    def test_aggregator_origin_is_profile_bound_and_fails_closed_on_lineage_mismatch(self):
        fixture = persist_aggregator_origin_fixture(self.store)
        learned = fixture["learned"]
        request = fixture["request"]
        operation_id = fixture["operation_id"]
        candidate_id = fixture["candidate_id"]
        origin_audit_id = fixture["source_audit_id"]
        original_source_id = request["company_source_id"]

        rows = self._reopen_and_read_view(profile_id="fixture")
        view = next(row for row in rows if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertEqual(event["details"]["discovered_from"], {
            "origin_label": "Remotive", "job_id": fixture["origin_job_id"],
        })
        unscoped = next(row for row in self._reopen_and_read_view() if row["id"] == learned["id"])
        unscoped_event = next(item for item in unscoped["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", unscoped_event["details"])

        # A duplicate verifier receipt must not borrow the candidate loaded
        # through the valid request above. Include a third exact request pair
        # without a verifier so the aggregate overflow guard does not mask the
        # cross-request ambiguity case.
        duplicate_source = sources.upsert_company_job_source(self.store,
            company_id=request["company_id"], provider="greenhouse", tenant_identifier="example",
            career_url="https://employer.example/duplicate-careers",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/example/duplicate-jobs",
            collection_strategy="API", confidence=0.99, discovered_automatically=True)
        unverified_source = sources.upsert_company_job_source(self.store,
            company_id=request["company_id"], provider="greenhouse", tenant_identifier="example",
            career_url="https://employer.example/unverified-careers",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/example/unverified-jobs",
            collection_strategy="API", confidence=0.99, discovered_automatically=True)
        with self.store.engine.connect() as connection:
            learned_collector_id = connection.execute(select(m.company_sources.c.collector_source_id).where(
                m.company_sources.c.id == learned["id"])).scalar_one()
            original_verifier_payload = dict(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED",
            )).scalar_one())

        def add_request_pair(source, suffix, *, add_duplicate_verifier):
            request_id = identity("origin-ambiguity", request["id"], suffix)
            revision = request["revision"] + 100 + suffix
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_sources).where(m.company_sources.c.id == source["id"])
                    .values(collector_source_id=learned_collector_id))
                copied_request = dict(request)
                copied_request.update(id=request_id, company_source_id=source["id"],
                    operation_id=None, revision=revision, created_at=now(), last_seen_at=now())
                upsert(connection, m.company_discovery_requests, copied_request)
                operation_id = enqueue_operation(None, "COMPANY_DISCOVER", request["company_id"], {
                    "discovery_request_id": request_id,
                    "discovery_request_revision": revision,
                    "profile_id": "fixture",
                    "profile_version": request["profile_version"],
                }, connection=connection)
                connection.execute(update(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id).values(operation_id=operation_id))
                store_source_payload = {
                    "company_source_id": source["id"], "discovery_request_id": request_id,
                    "discovery_operation_id": operation_id,
                }
                self.store._audit(connection, request["company_id"], "COMPANY_SOURCE_DISCOVERED",
                    store_source_payload)
                self.store._audit(connection, request_id, "COMPANY_DISCOVERY_REQUEST_AUTHORIZED", {
                    "operation_id": operation_id,
                    "authorization": "AGGREGATOR_BOOTSTRAP_PENDING",
                    "new_revision": revision,
                })
                verifier_payload = dict(original_verifier_payload)
                verifier_payload.update(revision=revision, candidate_id=candidate_id)
                if add_duplicate_verifier:
                    self.store._audit(connection, request_id,
                        "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED", verifier_payload)
                    self.store._audit(connection, request_id,
                        "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED", verifier_payload)
            return request_id

        add_request_pair(duplicate_source, 1, add_duplicate_verifier=True)
        add_request_pair(unverified_source, 2, add_duplicate_verifier=False)
        ambiguous_rows = self._reopen_and_read_view(profile_id="fixture")
        duplicate_view = next(row for row in ambiguous_rows if row["id"] == duplicate_source["id"])
        duplicate_event = next(item for item in duplicate_view["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", duplicate_event["details"])
        original_view = next(row for row in ambiguous_rows if row["id"] == learned["id"])
        original_event = next(item for item in original_view["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertEqual(original_event["details"]["discovered_from"]["job_id"], fixture["origin_job_id"])

        # The audit pins the candidate selected at discovery time. Later
        # resolver/profile updates do not invalidate that historical proof.
        with self.store.engine.begin() as connection:
            original_candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id)).mappings().one())
            later_candidate = {key: original_candidate[key] for key in (
                "posting_id", "posting_snapshot_id", "company_source_id", "quality_observation_id",
                "first_party_observed", "normalized", "application_url")}
            later_candidate.update(id="later-selected-candidate", observed_at=now())
            upsert(connection, m.posting_value_candidates, later_candidate)
            job = connection.execute(select(m.jobs).where(m.jobs.c.id == request["trigger_job_id"]))
            job_row = dict(job.mappings().one())
            attributes = dict(job_row["attributes"])
            resolution = dict(attributes.get("source_resolution") or {})
            resolution["selected_candidate_id"] = "later-selected-candidate"
            attributes["source_resolution"] = resolution
            connection.execute(update(m.jobs).where(m.jobs.c.id == request["trigger_job_id"])
                .values(attributes=attributes))
        profile = self.store.profile("fixture")
        profile["name"] = profile["name"] + " Updated"
        self.store.save_profile(profile, expected_version=profile["version"])
        view = next(row for row in self._reopen_and_read_view(profile_id="fixture") if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertEqual(event["details"]["discovered_from"]["job_id"], fixture["origin_job_id"])

        other_profile = deepcopy(PROFILE)
        other_profile["id"] = "other-fixture"
        self.store.save_profile(other_profile)
        with self.store.engine.begin() as connection:
            record_company_discovered(connection, "other-fixture", request["company_id"])
        with self.store.engine.begin() as connection:
            request_row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"])).mappings().one()
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"])
                .values(profile_id="other-fixture"))
        for viewer_profile in ("fixture", "other-fixture"):
            mismatched_request_rows = self._reopen_and_read_view(profile_id=viewer_profile)
            mismatched_request_event = next(item for row in mismatched_request_rows if row["id"] == learned["id"]
                for item in row["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
            self.assertNotIn("discovered_from", mismatched_request_event["details"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"])
                .values(profile_id=request_row["profile_id"]))

        with self.store.engine.begin() as connection:
            operation_row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            original_operation_params = dict(operation_row["params"])
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                .values(params=dict(original_operation_params,
                    profile_version="mismatched-captured-version")))
        mismatched_version_rows = self._reopen_and_read_view(profile_id="fixture")
        mismatched_version_event = next(item for row in mismatched_version_rows if row["id"] == learned["id"]
            for item in row["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", mismatched_version_event["details"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                .values(params=original_operation_params))

        with self.store.engine.begin() as connection:
            original_candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id)).mappings().one())
            malformed = dict(original_candidate["normalized"])
            malformed.pop("title", None)
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(normalized=malformed))
        malformed_rows = sources.list_company_source_view(self.store, profile_id="fixture")
        malformed_event = next(item for row in malformed_rows if row["id"] == learned["id"]
            for item in row["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", malformed_event["details"])
        with self.store.engine.begin() as connection:
            malformed_nonfinite = dict(original_candidate["normalized"])
            malformed_attributes = dict(malformed_nonfinite["attributes"])
            malformed_attributes["confidence"] = float("nan")
            malformed_nonfinite["attributes"] = malformed_attributes
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(normalized=malformed_nonfinite))
        nonfinite_rows = sources.list_company_source_view(self.store, profile_id="fixture")
        nonfinite_event = next(item for row in nonfinite_rows if row["id"] == learned["id"]
            for item in row["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", nonfinite_event["details"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(normalized=original_candidate["normalized"]))

        for field, malformed_value in (("provider", ["remotive"]), ("source_id", {"id": "collector"})):
            malformed_lineage = dict(original_candidate["normalized"])
            malformed_lineage_attributes = dict(malformed_lineage["attributes"])
            malformed_lineage_attributes[field] = malformed_value
            malformed_lineage["attributes"] = malformed_lineage_attributes
            with self.store.engine.begin() as connection:
                connection.execute(update(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.id == candidate_id).values(normalized=malformed_lineage))
            malformed_lineage_rows = self._reopen_and_read_view(profile_id="fixture")
            malformed_lineage_event = next(item for row in malformed_lineage_rows if row["id"] == learned["id"]
                for item in row["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
            self.assertNotIn("discovered_from", malformed_lineage_event["details"])
            with self.store.engine.begin() as connection:
                connection.execute(update(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.id == candidate_id).values(normalized=original_candidate["normalized"]))

        with self.store.engine.begin() as connection:
            verifier = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED",
            )).mappings().one()
            original_verifier_payload = dict(verifier["payload"])
            connection.execute(update(m.audit).where(m.audit.c.id == verifier["id"])
                .values(payload=dict(original_verifier_payload, candidate_id={"candidate": candidate_id})))
        malformed_receipt_rows = self._reopen_and_read_view(profile_id="fixture")
        malformed_receipt_event = next(item for row in malformed_receipt_rows if row["id"] == learned["id"]
            for item in row["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", malformed_receipt_event["details"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(m.audit.c.id == verifier["id"])
                .values(payload=original_verifier_payload))

        def selected_query_count():
            count = 0
            def count_select(_connection, _cursor, statement, _parameters, _context, _executemany):
                nonlocal count
                if statement.lstrip().casefold().startswith("select"):
                    count += 1
            sqlalchemy_event.listen(self.store.engine, "before_cursor_execute", count_select)
            try:
                rows = sources.list_company_source_view(self.store, profile_id="fixture")
                return rows, count
            finally:
                sqlalchemy_event.remove(self.store.engine, "before_cursor_execute", count_select)

        _, base_query_count = selected_query_count()
        with self.store.engine.begin() as connection:
            for _ in range(4):
                self.store._audit(connection, request["company_id"], "COMPANY_SOURCE_DISCOVERED",
                    fixture["source_audit_payload"])
        repeated_rows, repeated_query_count = selected_query_count()
        self.assertLessEqual(repeated_query_count, base_query_count + 2)
        repeated_view = next(row for row in repeated_rows if row["id"] == learned["id"])
        self.assertTrue(all("discovered_from" not in item["details"]
            for item in repeated_view["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED"))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(company_source_id=learned["id"]))
        view = next(row for row in self._reopen_and_read_view(profile_id="fixture") if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", event["details"])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == candidate_id).values(company_source_id=original_source_id))
            audit = connection.execute(select(m.audit).where(
                m.audit.c.id == origin_audit_id)).mappings().one()
            bad_payload = dict(audit["payload"], discovery_request_id="wrong-request")
            connection.execute(update(m.audit).where(m.audit.c.id == audit["id"]).values(payload=bad_payload))
        view = next(row for row in self._reopen_and_read_view(profile_id="fixture") if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", event["details"])

        with self.store.engine.begin() as connection:
            audit = connection.execute(select(m.audit).where(m.audit.c.id == origin_audit_id)).mappings().one()
            payload = dict(audit["payload"], discovery_request_id=request["id"],
                discovery_operation_id="wrong-operation")
            connection.execute(update(m.audit).where(m.audit.c.id == audit["id"]).values(payload=payload))
        view = next(row for row in self._reopen_and_read_view(profile_id="fixture") if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", event["details"])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(m.audit.c.id == origin_audit_id)
                .values(payload=fixture["source_audit_payload"]))
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            operation_params = dict(operation["params"], profile_id="other-fixture")
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                .values(params=operation_params))
        view = next(row for row in self._reopen_and_read_view(profile_id="fixture") if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", event["details"])
        view = next(row for row in self._reopen_and_read_view(profile_id="other-fixture") if row["id"] == learned["id"])
        event = next(item for item in view["provenance"]["events"] if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", event["details"])

    def test_wwr_and_yubhub_origins_use_production_worker_lineage(self):
        """Supported aggregator origins survive their real collector/worker path."""
        from tests.integration.test_acceptance_public_employer import employer_context
        from tests.integration.test_aggregator_bootstrap_collection import AggregatorBootstrapCollectionTests
        from tests.integration.test_aggregator_bootstrap_worker import AggregatorBootstrapWorkerTests
        from services.discovery.sources.collect import collect_source, configure_source

        def read_view(store, root, profile_id):
            app = create_app(store, "http://127.0.0.1:9", root / "outputs",
                             operation_mode="FIXTURE")
            with TestClient(app) as client:
                response = client.get("/company-sources/view", params={"profile_id": profile_id})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()["company_sources"]

        def verify_actual_context(store, root, source_id, provider, expected_job_id):
            rows = read_view(store, root, "fixture")
            row = next(item for item in rows if any(
                event["action"] == "COMPANY_SOURCE_DISCOVERED"
                and event["details"].get("discovered_from", {}).get("job_id") == expected_job_id
                for event in item["provenance"]["events"]))
            company_source_id = row["id"]
            with store.engine.connect() as connection:
                audit = dict(connection.execute(select(m.audit).where(
                    m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                    m.audit.c.payload["company_source_id"].as_string() == company_source_id,
                )).mappings().one())
                request_id = audit["payload"]["discovery_request_id"]
                request = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id)).mappings().one())
                origin_source = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == request["company_source_id"])).mappings().one())
            self.assertEqual(request["profile_id"], "fixture")
            self.assertEqual((origin_source["provider"], origin_source["collector_source_id"]),
                             (provider, source_id))
            discovered = next(item for item in row["provenance"]["events"]
                              if item["action"] == "COMPANY_SOURCE_DISCOVERED")
            self.assertEqual(discovered["details"]["discovered_from"], {
                "origin_label": {"wwr": "We Work Remotely", "yubhub": "YubHub"}[provider],
                "job_id": expected_job_id,
            })
            # The profile association is necessary; an unscoped view and a
            # different profile never receive the source-job attribution.
            app = create_app(store, "http://127.0.0.1:9", root / "outputs",
                             operation_mode="FIXTURE")
            with TestClient(app) as client:
                unscoped = client.get("/company-sources/view")
                self.assertEqual(unscoped.status_code, 200, unscoped.text)
                unscoped_rows = unscoped.json()["company_sources"]
                unscoped_row = next(item for item in unscoped_rows if item["id"] == company_source_id)
                unscoped_event = next(item for item in unscoped_row["provenance"]["events"]
                                      if item["action"] == "COMPANY_SOURCE_DISCOVERED")
                self.assertNotIn("discovered_from", unscoped_event["details"])
                other_profile = deepcopy(PROFILE)
                other_profile.update(id="not-the-owner", name="Other owner")
                store.save_profile(other_profile)
                other = client.get("/company-sources/view", params={"profile_id": "not-the-owner"})
                self.assertEqual(other.status_code, 200, other.text)
                other_row = next((item for item in other.json()["company_sources"]
                                  if item["id"] == company_source_id), None)
                if other_row is not None:
                    other_event = next(item for item in other_row["provenance"]["events"]
                                       if item["action"] == "COMPANY_SOURCE_DISCOVERED")
                    self.assertNotIn("discovered_from", other_event["details"])

                # A real production receipt with broken original request/op
                # binding becomes unknown; no label is guessed from the feed.
                with store.engine.begin() as connection:
                    payload = dict(audit["payload"])
                    payload["discovery_request_id"] = "unrelated-request"
                    connection.execute(update(m.audit).where(m.audit.c.id == audit["id"])
                                       .values(payload=payload))
                mismatched = client.get("/company-sources/view", params={"profile_id": "fixture"})
                self.assertEqual(mismatched.status_code, 200, mismatched.text)
                mismatch_row = next(item for item in mismatched.json()["company_sources"]
                                    if item["id"] == company_source_id)
                mismatch_event = next(item for item in mismatch_row["provenance"]["events"]
                                      if item["action"] == "COMPANY_SOURCE_DISCOVERED")
                self.assertNotIn("discovered_from", mismatch_event["details"])

        # YubHub uses the real adapter, its bounded MockTransport collection,
        # the ordinary controlled worker and reopened mounted readback.
        yubhub = employer_context("yubhub")
        fixture, _reader, source, _initial, _evidence = next(yubhub)
        reopened = Store(fixture.case.url)
        try:
            verify_actual_context(reopened, fixture.output_dir,
                                  source["id"], "yubhub", "job_325efb42-19c")
        finally:
            reopened.engine.dispose()
            yubhub.close()

        # WWR is admitted through the same production collector/worker path.
        # Only the remote RSS transport is replaced by a fixed local fixture.
        original_parent = AggregatorBootstrapCollectionTests.parent_operation

        def parent(case, *args, **kwargs):
            case.source_id = configure_source(case.store, "default", provider="wwr", rate_limit=1)
            return original_parent(case, *args, **kwargs)

        def collect_wwr(case, profile_id="fixture", check=None, **lineage):
            description = html.escape(case.rows[0]["description"], quote=False)
            feed = f'''<?xml version="1.0"?><rss version="2.0"><channel>
              <title>We Work Remotely</title><link>https://weworkremotely.com/remote-jobs.rss</link>
              <description>Fixture feed</description><item>
                <title>Acme Cloud: Senior Python Engineer</title>
                <description>{description}</description>
                <guid>https://weworkremotely.com/remote-jobs/acme-cloud-senior-python-engineer</guid>
                <link>https://weworkremotely.com/remote-jobs/acme-cloud-senior-python-engineer</link>
                <pubDate>Tue, 06 Oct 2026 12:00:00 +0000</pubDate>
                <country>United States</country><state>California</state>
              </item></channel></rss>'''
            transport = httpx.MockTransport(lambda request: httpx.Response(
                200, content=feed.encode("utf-8"), headers={"content-type": "application/rss+xml"}))
            with patch.object(PublicCompanyClient, "_request_once",
                              side_effect=AssertionError("No employer network during WWR collection")):
                return collect_source(case.store, case.source_id, profile_id,
                                      check=check, transport=transport, **lineage)

        worker = AggregatorBootstrapWorkerTests()
        reopened = None
        try:
            with ExitStack() as patches:
                patches.enter_context(patch.object(AggregatorBootstrapCollectionTests,
                                                   "parent_operation", parent))
                patches.enter_context(patch.object(AggregatorBootstrapCollectionTests,
                                                   "collect", collect_wwr))
                worker.setUp()
            self.assertEqual(worker._execute()["status"], "COMPLETED")
            reopened = Store(worker.case.url)
            verify_actual_context(reopened, worker.output_dir,
                                  worker.case.source_id, "wwr",
                                  "acme-cloud-senior-python-engineer")
        finally:
            if reopened is not None:
                reopened.engine.dispose()
            worker.doCleanups()


    def test_malformed_boolean_revision_cannot_hide_behind_valid_sibling(self):
        fixture = persist_aggregator_origin_fixture(self.store)
        request, learned = fixture["request"], fixture["learned"]
        operation_id = fixture["operation_id"]
        with self.store.engine.begin() as connection:
            request_row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"])).mappings().one()
            operation_row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            authorization = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED")).mappings().one()
            verifier = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED")).mappings().one()
            request["revision"] = 1
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]).values(revision=1))
            operation_params = dict(operation_row["params"], discovery_request_revision=1)
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                .values(params=operation_params))
            authorization_payload = dict(authorization["payload"], new_revision=1)
            connection.execute(update(m.audit).where(m.audit.c.id == authorization["id"])
                .values(payload=authorization_payload))
            verifier_payload = dict(verifier["payload"], revision=1)
            connection.execute(update(m.audit).where(m.audit.c.id == verifier["id"])
                .values(payload=verifier_payload))

        # Add one separately authorized context without a verifier so the
        # malformed matching row does not trip the aggregate overflow cap.
        extra_source = sources.upsert_company_job_source(self.store,
            company_id=request["company_id"], provider="greenhouse", tenant_identifier="example",
            career_url="https://employer.example/no-verifier-careers",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/example/no-verifier-jobs",
            collection_strategy="API", confidence=0.99, discovered_automatically=True)
        extra_request_id = identity("malformed-revision-control", request["id"])
        extra_revision = request_row["revision"] + 100
        with self.store.engine.begin() as connection:
            collector_id = connection.execute(select(m.company_sources.c.collector_source_id).where(
                m.company_sources.c.id == learned["id"])).scalar_one()
            connection.execute(update(m.company_sources).where(m.company_sources.c.id == extra_source["id"])
                .values(collector_source_id=collector_id))
            extra_request = dict(request_row)
            extra_request.update(id=extra_request_id, company_source_id=extra_source["id"],
                operation_id=None, revision=extra_revision, created_at=now(), last_seen_at=now())
            upsert(connection, m.company_discovery_requests, extra_request)
            extra_operation_id = enqueue_operation(None, "COMPANY_DISCOVER", request["company_id"], {
                "discovery_request_id": extra_request_id,
                "discovery_request_revision": extra_revision,
                "profile_id": "fixture",
                "profile_version": request_row["profile_version"],
            }, connection=connection)
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == extra_request_id).values(operation_id=extra_operation_id))
            self.store._audit(connection, request["company_id"], "COMPANY_SOURCE_DISCOVERED", {
                "company_source_id": extra_source["id"],
                "discovery_request_id": extra_request_id,
                "discovery_operation_id": extra_operation_id,
            })
            self.store._audit(connection, extra_request_id, "COMPANY_DISCOVERY_REQUEST_AUTHORIZED", {
                "operation_id": extra_operation_id,
                "authorization": "AGGREGATOR_BOOTSTRAP_PENDING",
                "new_revision": extra_revision,
            })
            self.store._audit(connection, request["id"],
                "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED",
                dict(verifier_payload, revision=True))
            malformed = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED",
                m.audit.c.id != verifier["id"])).mappings().one()

        rows = self._reopen_and_read_view(profile_id="fixture")
        original_view = next(row for row in rows if row["id"] == learned["id"])
        original_event = next(item for item in original_view["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertNotIn("discovered_from", original_event["details"])

        with self.store.engine.begin() as connection:
            connection.execute(m.audit.delete().where(m.audit.c.id == malformed["id"]))
        rows = self._reopen_and_read_view(profile_id="fixture")
        original_view = next(row for row in rows if row["id"] == learned["id"])
        original_event = next(item for item in original_view["provenance"]["events"]
            if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertEqual(original_event["details"]["discovered_from"]["job_id"], fixture["origin_job_id"])

    def test_ambiguous_domains_and_unavailable_confidence_never_fabricate_values(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "ambiguous-co",
                "name": "Ambiguous Co",
                "domain": "",
            })
        record_company_domain(
            self.store, "ambiguous-co", "alpha.example",
            "FIRST_PARTY_JOB_LINK", ["candidate alpha"],
        )
        record_company_domain(
            self.store, "ambiguous-co", "beta.example",
            "FIRST_PARTY_JOB_LINK", ["candidate beta"],
        )
        source = sources.upsert_company_job_source(
            self.store,
            company_id="ambiguous-co",
            provider="rss",
            tenant_identifier="ambiguous",
            career_url="https://alpha.example/careers",
            feed_url="https://alpha.example/careers/jobs.xml",
            collection_strategy="RSS",
            discovered_automatically=True,
            confidence=0.88,
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_sources)
                .where(m.company_sources.c.id == source["id"])
                .values(confidence=1.5)
            )
            self.store._audit(connection, "ambiguous-co", "COMPANY_SOURCE_DISCOVERED", {
                "provider": "rss",
                "note": "legacy unlinked event",
            })

        self.store.engine.dispose()
        rows = self._reopen_and_read_view()
        self.assertEqual(len(rows), 1)
        row = rows[0]

        self.assertIsNone(row["official_domain"])
        self.assertIsNone(row["confidence"])
        self.assertEqual(row["status"], "COMPANY_SOURCE_REVIEW_REQUIRED")
        self.assertIsNone(row["provenance"]["domain_method"])
        self.assertTrue(row["provenance"]["domain_candidates_ambiguous"])
        self.assertEqual(row["provenance"]["tenant_evidence"], [])
        self.assertEqual(row["provenance"]["events"], [])
        self.assertFalse(row["provenance"]["source_linked_history_available"])

    def test_reopened_provenance_preserves_url_and_payload_redaction(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "redacted-co",
                "name": "Redacted Co",
                "domain": "",
            })
        source = sources.upsert_company_job_source(
            self.store,
            company_id="redacted-co",
            provider="greenhouse",
            tenant_identifier="redacted",
            career_url="https://employer.example/careers?token=SECRET_TOKEN#SECRET_FRAG",
            public_api_url="https://boards-api.greenhouse.io/v1/boards/redacted/jobs",
            collection_strategy="API",
            discovered_automatically=True,
            confidence=0.92,
        )
        with self.store.engine.begin() as connection:
            self.store._audit(connection, "redacted-co", "COMPANY_SOURCE_DISCOVERED", {
                "company_source_id": source["id"],
                "provider": "greenhouse",
                "tenant": "redacted",
                "careers_url": "https://employer.example/careers?token=SECRET_TOKEN#SECRET_FRAG",
                "endpoint": "https://user:pass@boards-api.greenhouse.io/v1/boards/redacted/jobs",
                "secret": "SECRET_FIELD",
                "raw": {"resume": "PRIVATE_RESUME"},
            })

        self.store.engine.dispose()
        rows = self._reopen_and_read_view()
        self.assertEqual(len(rows), 1)
        row = rows[0]

        self.assertEqual(row["career_url"], "https://employer.example/careers")
        events = row["provenance"]["events"]
        self.assertEqual(len(events), 1)
        details = events[0]["details"]
        self.assertEqual(details["careers_url"], "https://employer.example/careers")
        self.assertNotIn("endpoint", details)
        self.assertNotIn("secret", details)
        self.assertNotIn("raw", details)
        serialized = json.dumps(row)
        for forbidden in ("SECRET_TOKEN", "SECRET_FRAG", "user:pass", "SECRET_FIELD", "PRIVATE_RESUME"):
            self.assertNotIn(forbidden, serialized)


if __name__ == "__main__":
    unittest.main()
