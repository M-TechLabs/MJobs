"""MJ-REQ-079: Employer discovery provenance, origin, and redaction across restart."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import sources
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.requests import approve_discovery_request, list_discovery_requests
from services.company_discovery.triggers import queue_company_discovery
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import Greenhouse
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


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
            confirm_company_identity=True,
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
