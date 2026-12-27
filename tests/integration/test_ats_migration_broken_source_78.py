"""Issue #78 / MJ-REQ-077: broken Greenhouse source redirect detection and reopen.

The normal source-failure trigger queues a bounded KNOWN_SOURCE_BROKEN
rediscovery for an enrolled Greenhouse collector.  When the verified employer
career URL then redirects to Workday (or advertises Workday same-origin without
an approved replacement), the worker records reviewable detection evidence
without fetching the denied destination or creating a replacement source.  The
prior Greenhouse source, collector, jobs and history survive a Store reopen.
"""
import json
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.sources import list_company_job_sources
from services.discovery.sources.greenhouse import Greenhouse
from workers.tasks import execute_operation
import tests.integration.test_source_rediscovery_reenrollment_authority_57 as source_failure


WORKDAY_REDIRECT = (
    "https://acme.wd5.myworkdayjobs.com/en-US/careers?utm_source=secret_ref"
)
WORKDAY_CAREERS_HTML = (
    "<html><head><title>Careers at Example Systems</title>"
    '<script src="https://acme.wd5.myworkdayjobs.com/wday/assets/embed.js"></script>'
    "</head><body><h1>Careers</h1>"
    '<iframe src="https://acme.wd5.myworkdayjobs.com/en-US/careers"></iframe>'
    "</body></html>"
)
AMBIGUOUS_CAREERS_HTML = (
    '<div data-ats-provider="greenhouse"></div>'
    '<div data-ats-provider="workday"></div>'
)
_SOURCE_FIELDS = (
    "id",
    "company_id",
    "provider",
    "tenant",
    "endpoint",
    "career_url",
    "collection_strategy",
    "enabled",
    "priority",
    "origin",
    "discovered_automatically",
    "ats_tenant_id",
    "collector_source_id",
)


class BrokenGreenhouseSourceMigration78Tests(unittest.TestCase):
    """A failed Greenhouse collector drives the real rediscovery path."""

    _BASE = source_failure.SourceRediscoveryReenrollmentAuthority57Tests
    setUp = _BASE.setUp
    _enroll_bound_source = _BASE._enroll_bound_source
    _page = _BASE._page
    _board = _BASE._board
    _fail = _BASE._fail
    _operations = _BASE._operations
    _operation_row = _BASE._operation_row

    def tearDown(self):
        self.store.engine.dispose()

    def _snapshot_history(self, store):
        with store.engine.connect() as connection:
            return {
                "jobs": [
                    dict(row)
                    for row in connection.execute(
                        select(m.jobs).order_by(m.jobs.c.id)
                    ).mappings()
                ],
                "postings": [
                    dict(row)
                    for row in connection.execute(
                        select(m.postings).order_by(m.postings.c.id)
                    ).mappings()
                ],
                "snapshots": [
                    dict(row)
                    for row in connection.execute(
                        select(m.posting_snapshots).order_by(m.posting_snapshots.c.id)
                    ).mappings()
                ],
                "routes": [
                    dict(row)
                    for row in connection.execute(
                        select(m.routes).order_by(m.routes.c.id)
                    ).mappings()
                ],
            }

    def _workday_reviews(self, store):
        with store.engine.connect() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    select(m.audit)
                    .where(
                        m.audit.c.entity_id == "canonical-employer",
                        m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                    )
                    .order_by(m.audit.c.timestamp, m.audit.c.id)
                ).mappings()
            ]
        return [row for row in rows if row["payload"].get("provider") == "workday"]

    def _run_broken_source_rediscovery(self, fetch_page):
        self._fail("SOURCE_HTTP_404")
        operations = self._operations()
        self.assertEqual(len(operations), 1, operations)
        operation = operations[0]
        self.assertEqual(operation["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")

        requests = []

        def bounded_fetch(client, url, deadline):
            requests.append(url)
            return fetch_page(url)

        with (
            patch.dict(os.environ, self.env),
            patch.object(
                PublicCompanyClient,
                "_request_once",
                new=lambda client, url, deadline: bounded_fetch(
                    client, url, deadline
                ),
            ),
            patch.object(
                Greenhouse,
                "_get",
                side_effect=AssertionError(
                    "broken-source migration detection must not read a new board"
                ),
            ),
        ):
            result = execute_operation(operation["id"])
        return result, operation, requests

    def test_failed_greenhouse_source_redirect_to_workday_records_detection_and_preserves_history_after_reopen(self):
        bound = {
            key: self.bound[key] for key in _SOURCE_FIELDS
        }
        before = self._snapshot_history(self.store)

        def fetch_page(url):
            request = httpx.Request("GET", url)
            self.assertEqual(request.url.host, "employer.example")
            if request.url.path == "/robots.txt":
                return httpx.Response(
                    200,
                    text="User-agent: *\nAllow: /",
                    request=request,
                )
            if request.url.path == "/careers":
                return httpx.Response(
                    302,
                    headers={"location": WORKDAY_REDIRECT},
                    text="",
                    request=request,
                )
            self.fail(f"unexpected redirect migration fetch: {url}")

        result, operation, requests = self._run_broken_source_rediscovery(fetch_page)
        url = self.store.url

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "REDIRECT_BLOCKED", result)
        self.assertEqual(
            requests,
            [
                "https://employer.example/robots.txt",
                "https://employer.example/careers",
            ],
        )
        self.assertNotIn(
            "myworkdayjobs",
            " ".join(requests),
        )
        self.assertEqual(operation["entity_id"], "canonical-employer")

        reviews = self._workday_reviews(self.store)
        self.assertEqual(len(reviews), 1, reviews)
        payload = reviews[0]["payload"]
        self.assertEqual(payload["status"], "MATCH")
        self.assertIn("REDIRECT_HOSTNAME", payload["evidence"])
        self.assertFalse(payload["application_supported"])
        self.assertEqual(
            payload["visible_careers_url"], "https://employer.example/careers"
        )
        self.assertEqual(
            {candidate["provider"] for candidate in payload["candidates"]},
            {"workday"},
        )
        self.assertEqual(payload["company_source_id"], bound["id"])
        self.assertEqual(
            payload["redirect_detection"],
            {
                "provider": "workday",
                "tenant": "acme",
                "verified": False,
                "destination_fetched": False,
            },
        )
        serialized = json.dumps(payload)
        for excluded in ("secret_ref", "utm_source", "myworkdayjobs"):
            self.assertNotIn(excluded, serialized)

        self.store.engine.dispose()
        reopened = Store(url)
        self.store = reopened
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self.assertEqual(
                {key: sources[0][key] for key in _SOURCE_FIELDS},
                bound,
            )
            self.assertEqual(self._snapshot_history(reopened), before)
            self.assertEqual(len(self._workday_reviews(reopened)), 1)
            terminal = self._operation_row(operation["id"])
            self.assertEqual(terminal["state"], "BLOCKED")
            self.assertEqual(terminal["error"], "REDIRECT_BLOCKED")
            with reopened.engine.connect() as connection:
                tenants = list(
                    connection.execute(
                        select(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                collectors = list(connection.execute(select(m.job_sources)).mappings())
            self.assertEqual([row["provider"] for row in tenants], ["greenhouse"])
            self.assertEqual([row["provider"] for row in collectors], ["greenhouse"])
            self.assertTrue(collectors[0]["enabled"])
            self.assertEqual(collectors[0]["id"], self.collector["id"])
        finally:
            reopened.engine.dispose()

    def test_failed_greenhouse_source_same_origin_workday_evidence_refuses_without_replacing_source_after_reopen(self):
        bound = {
            key: self.bound[key] for key in _SOURCE_FIELDS
        }
        before = self._snapshot_history(self.store)

        def fetch_page(url):
            request = httpx.Request("GET", url)
            self.assertEqual(request.url.host, "employer.example")
            if request.url.path == "/robots.txt":
                return httpx.Response(
                    200,
                    text="User-agent: *\nAllow: /",
                    request=request,
                )
            if request.url.path == "/careers":
                return httpx.Response(
                    200,
                    text=WORKDAY_CAREERS_HTML,
                    request=request,
                )
            self.fail(f"unexpected same-origin migration fetch: {url}")

        result, operation, requests = self._run_broken_source_rediscovery(fetch_page)
        url = self.store.url

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(
            result["error_category"],
            "COMPANY_ATS_ENUMERATION_UNSUPPORTED",
            result,
        )
        self.assertEqual(
            requests,
            [
                "https://employer.example/robots.txt",
                "https://employer.example/careers",
            ],
        )

        reviews = self._workday_reviews(self.store)
        self.assertEqual(len(reviews), 1, reviews)
        payload = reviews[0]["payload"]
        self.assertEqual(payload["status"], "MATCH")
        self.assertTrue(
            {"SCRIPT_URL", "NETWORK_ENDPOINT"}.issubset(set(payload["evidence"])),
            payload,
        )
        self.assertFalse(payload["application_supported"])
        self.assertEqual(
            payload["visible_careers_url"], "https://employer.example/careers"
        )
        self.assertEqual(
            {candidate["provider"] for candidate in payload["candidates"]},
            {"workday"},
        )
        self.assertEqual(payload["company_source_id"], bound["id"])

        self.store.engine.dispose()
        reopened = Store(url)
        self.store = reopened
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self.assertEqual(
                {key: sources[0][key] for key in _SOURCE_FIELDS},
                bound,
            )
            self.assertEqual(self._snapshot_history(reopened), before)
            self.assertEqual(len(self._workday_reviews(reopened)), 1)
            terminal = self._operation_row(operation["id"])
            self.assertEqual(terminal["state"], "BLOCKED")
            self.assertEqual(
                terminal["error"], "COMPANY_ATS_ENUMERATION_UNSUPPORTED"
            )
            with reopened.engine.connect() as connection:
                tenants = list(
                    connection.execute(
                        select(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                collectors = list(connection.execute(select(m.job_sources)).mappings())
                source_count = connection.execute(
                    select(m.company_sources)
                ).all()
            self.assertEqual([row["provider"] for row in tenants], ["greenhouse"])
            self.assertEqual([row["provider"] for row in collectors], ["greenhouse"])
            self.assertTrue(collectors[0]["enabled"])
            self.assertEqual(collectors[0]["id"], self.collector["id"])
            self.assertEqual(len(source_count), 1)
        finally:
            reopened.engine.dispose()

    def test_failed_greenhouse_source_ambiguous_ats_evidence_refuses_and_preserves_history_after_reopen(self):
        bound = {
            key: self.bound[key] for key in _SOURCE_FIELDS
        }
        before = self._snapshot_history(self.store)

        def fetch_page(url):
            request = httpx.Request("GET", url)
            self.assertEqual(request.url.host, "employer.example")
            if request.url.path == "/robots.txt":
                return httpx.Response(
                    200,
                    text="User-agent: *\nAllow: /",
                    request=request,
                )
            if request.url.path == "/careers":
                return httpx.Response(
                    200,
                    text=AMBIGUOUS_CAREERS_HTML,
                    request=request,
                )
            self.fail(f"unexpected ambiguous migration fetch: {url}")

        result, operation, requests = self._run_broken_source_rediscovery(fetch_page)
        url = self.store.url

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(
            result["error_category"], "COMPANY_ATS_REVIEW_REQUIRED", result
        )
        self.assertEqual(
            requests,
            [
                "https://employer.example/robots.txt",
                "https://employer.example/careers",
            ],
        )
        with self.store.engine.connect() as connection:
            reviews = [
                dict(row)
                for row in connection.execute(
                    select(m.audit).where(
                        m.audit.c.entity_id == "canonical-employer",
                        m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                    )
                ).mappings()
            ]
        ambiguous = [
            row
            for row in reviews
            if row["payload"].get("status") == "AMBIGUOUS"
        ]
        self.assertEqual(len(ambiguous), 1, reviews)
        self.assertEqual(
            {candidate["provider"] for candidate in ambiguous[0]["payload"]["candidates"]},
            {"greenhouse", "workday"},
        )
        self.assertFalse(ambiguous[0]["payload"]["application_supported"])

        self.store.engine.dispose()
        reopened = Store(url)
        self.store = reopened
        try:
            sources = list_company_job_sources(reopened, "canonical-employer")
            self.assertEqual(len(sources), 1)
            self.assertEqual(
                {key: sources[0][key] for key in _SOURCE_FIELDS},
                bound,
            )
            self.assertEqual(self._snapshot_history(reopened), before)
            terminal = self._operation_row(operation["id"])
            self.assertEqual(terminal["state"], "BLOCKED")
            self.assertEqual(terminal["error"], "COMPANY_ATS_REVIEW_REQUIRED")
            with reopened.engine.connect() as connection:
                persisted_reviews = list(
                    connection.execute(
                        select(m.audit).where(
                            m.audit.c.entity_id == "canonical-employer",
                            m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
                        )
                    ).mappings()
                )
                tenants = list(
                    connection.execute(
                        select(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.company_id == "canonical-employer"
                        )
                    ).mappings()
                )
                collectors = list(
                    connection.execute(select(m.job_sources)).mappings()
                )
            self.assertTrue(
                any(
                    row["payload"].get("status") == "AMBIGUOUS"
                    for row in persisted_reviews
                )
            )
            self.assertEqual([row["provider"] for row in tenants], ["greenhouse"])
            self.assertEqual([row["provider"] for row in collectors], ["greenhouse"])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
