"""MJ-REQ-018 (#19): monitoring verify/refresh persist feed declaration provenance."""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.audit_history import record_company_source_enrolled
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    _feed_declaration_admission,
    configure_monitoring,
    queue_refresh,
    queue_verify,
    source_version,
)
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class MonitoringFeedProvenance018Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'monitor.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(
            self.store,
            {
                "id": "prov-search",
                "profile_id": "fixture",
                "name": "Provenance fixture",
                "source_ids": [],
            },
        )
        self.company = identity("provenance-employer", "https://employer.example")
        with self.store.engine.begin() as c:
            upsert(
                c,
                m.companies,
                {"id": self.company, "name": "Provenance Employer", "domain": ""},
            )
        self.source = upsert_company_job_source(
            self.store,
            company_id=self.company,
            provider="json_feed",
            tenant_identifier=self.company,
            career_url="https://employer.example/careers",
            public_api_url="https://employer.example/jobs.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.45,
        )
        with self.store.engine.begin() as c:
            record_company_source_enrolled(c, "fixture", self.company, self.source["id"])
        record_company_domain(
            self.store,
            self.company,
            "employer.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["Synthetic fixture authority"],
        )
        configure_monitoring(
            self.store, self.source["id"], source_version(self.source), 0, 3600
        )
        self.env = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "out"),
        }
        self.feed_content_type = "application/feed+json; charset=utf-8"
        self.pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/careers": '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
            "/jobs.json": json.dumps(
                {
                    "version": "https://jsonfeed.org/version/1.1",
                    "items": [
                        {
                            "id": "job-1",
                            "title": "Platform Engineer",
                            "content_text": "Synthetic role description",
                            "url": "https://employer.example/jobs/1",
                        }
                    ],
                }
            ),
            "/jobs/1": "<html><body>Apply</body></html>",
        }

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _fetch(self, url, _deadline):
        def respond(request):
            content_type = (
                self.feed_content_type
                if request.url.path == "/jobs.json"
                else "text/html"
            )
            return httpx.Response(
                200,
                text=self.pages.get(request.url.path, ""),
                request=request,
                headers={"content-type": content_type},
            )

        with httpx.MockTransport(respond) as transport:
            return transport.handle_request(httpx.Request("GET", url))

    def _run_operation(self, operation_id):
        with patch.dict(os.environ, self.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self._fetch
        ):
            return execute_operation(operation_id)

    def _latest_audit_payload(self, action):
        with self.store.engine.connect() as c:
            row = (
                c.execute(
                    select(m.audit.c.payload)
                    .where(
                        m.audit.c.entity_id == self.source["id"],
                        m.audit.c.action == action,
                    )
                    .order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
                )
                .mappings()
                .first()
            )
        self.assertIsNotNone(row)
        return row["payload"]

    def test_verify_records_verified_feed_declaration(self):
        queued = queue_verify(
            self.store,
            self.source["id"],
            "fixture",
            source_version(self.source),
            1,
            "verify-prov-ok",
        )
        result = self._run_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)

        payload = self._latest_audit_payload("COMPANY_SOURCE_VERIFIED")
        self.assertEqual(
            payload["feed_declaration"],
            {
                "page_url": "https://employer.example/careers",
                "media_type": "application/feed+json",
                "basis": "EXPLICIT_JSON_FEED",
                "endpoint_documentation_verified": True,
                "verification": {
                    "status": "VERIFIED",
                    "basis": "SAME_ORIGIN_DECLARATION_AND_OBSERVED_FORMAT",
                    "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                    "precedence_order": 2,
                    "observed_media_type": "JSON_FEED",
                    "observed_format": "JSON_FEED",
                    "reasons": [],
                },
            },
        )

    def test_verify_downgrades_mismatched_response_media_type(self):
        self.feed_content_type = "text/html; charset=utf-8"
        queued = queue_verify(
            self.store,
            self.source["id"],
            "fixture",
            source_version(self.source),
            1,
            "verify-prov-mismatch",
        )
        result = self._run_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)

        declaration = self._latest_audit_payload("COMPANY_SOURCE_VERIFIED")[
            "feed_declaration"
        ]
        self.assertFalse(declaration["endpoint_documentation_verified"])
        self.assertEqual(declaration["verification"]["status"], "UNVERIFIED")
        self.assertEqual(
            declaration["verification"]["precedence_tier"], "PUBLIC_STRUCTURED_JSON"
        )
        self.assertEqual(declaration["verification"]["precedence_order"], 4)
        self.assertEqual(
            declaration["verification"]["reasons"], ["RESPONSE_MEDIA_TYPE_MISMATCH"]
        )

    def test_refresh_records_verified_feed_declaration(self):
        queued = queue_refresh(self.store, self.source["id"], "fixture")
        result = self._run_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)

        declaration = self._latest_audit_payload("COMPANY_SOURCE_REFRESHED")[
            "feed_declaration"
        ]
        self.assertTrue(declaration["endpoint_documentation_verified"])
        self.assertEqual(
            declaration["verification"]["precedence_tier"], "DOCUMENTED_PUBLIC_FEED"
        )
        self.assertEqual(declaration["verification"]["precedence_order"], 2)
        self.assertEqual(declaration["verification"]["observed_format"], "JSON_FEED")

    def test_refresh_downgrades_mismatched_response_media_type(self):
        # Serving the JSON Feed with text/html keeps it admissible only at the
        # lower PUBLIC_STRUCTURED_JSON tier, never DOCUMENTED_PUBLIC_FEED.
        self.feed_content_type = "text/html; charset=utf-8"
        queued = queue_refresh(self.store, self.source["id"], "fixture")
        result = self._run_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)

        declaration = self._latest_audit_payload("COMPANY_SOURCE_REFRESHED")[
            "feed_declaration"
        ]
        self.assertFalse(declaration["endpoint_documentation_verified"])
        self.assertEqual(
            declaration["verification"]["precedence_tier"],
            "PUBLIC_STRUCTURED_JSON",
        )
        self.assertEqual(declaration["verification"]["precedence_order"], 4)
        self.assertEqual(
            declaration["verification"]["reasons"],
            ["RESPONSE_MEDIA_TYPE_MISMATCH"],
        )

    def test_helper_ignores_missing_declaration_and_reads_case_insensitive_header(self):
        request = httpx.Request("GET", "https://employer.example/jobs.json")
        response = httpx.Response(
            200,
            text=self.pages["/jobs.json"],
            request=request,
            headers={"Content-Type": "application/feed+json"},
        )
        self.assertIsNone(
            _feed_declaration_admission(
                {"url": "https://employer.example/jobs.json", "strategy": "PUBLIC_JSON"},
                response,
            )
        )
        declaration = _feed_declaration_admission(
            {
                "url": "https://employer.example/jobs.json",
                "strategy": "PUBLIC_JSON",
                "declaration": {
                    "page_url": "https://employer.example/careers",
                    "media_type": "application/feed+json",
                    "basis": "EXPLICIT_JSON_FEED",
                    "endpoint_documentation_verified": False,
                },
            },
            response,
        )
        self.assertIsNotNone(declaration)
        self.assertTrue(declaration["endpoint_documentation_verified"])
        self.assertEqual(declaration["verification"]["observed_media_type"], "JSON_FEED")
