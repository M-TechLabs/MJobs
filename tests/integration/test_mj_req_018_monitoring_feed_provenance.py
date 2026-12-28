"""MJ-REQ-018 (#19): monitoring verify/refresh persist feed declaration provenance."""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.audit_history import record_company_source_enrolled
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    _feed_declaration_admission,
    _read_verify_receipt,
    _refresh_receipt_observation,
    _valid_feed_declaration_receipt,
    _validated_verify_authority,
    configure_monitoring,
    queue_refresh,
    queue_verify,
    source_version,
)
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.operations import company_refresh_saved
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
        self.documentation_url = "https://developers.greenhouse.io/job-board.html"
        self.pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/careers": (
                '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
                f'<link rel="documentation" href="{self.documentation_url}">'),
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

    def _run_operation(self, operation_id, *, documentation_failure=None):
        def fetch_documentation(url, _check):
            if documentation_failure is not None:
                raise documentation_failure
            return SimpleNamespace(
                url=url,
                text=(f'<a href="https://employer.example/jobs.json">'
                      "Employer public feed</a>"),
            )

        with patch.dict(os.environ, self.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self._fetch
        ), patch(
            "services.company_discovery.monitoring._fetch_external_feed_documentation",
            side_effect=fetch_documentation,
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
                "same_origin_declaration_verified": True,
                "external_documentation_url": self.documentation_url,
                "external_documentation_verified": True,
                "verification": {
                    "status": "VERIFIED",
                    "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
                    "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
                    "precedence_order": 2,
                    "observed_media_type": "JSON_FEED",
                    "observed_format": "JSON_FEED",
                    "external_documentation_url": self.documentation_url,
                    "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
                    "external_documentation_redirect_chain": [
                        self.documentation_url, self.documentation_url,
                    ],
                    "reasons": [],
                },
            },
        )

    def test_verify_readback_adds_only_bounded_recognized_failure_reason(self):
        self.pages["/careers"] = "<html>feed declaration temporarily missing</html>"
        request_id = "verify-readback-failure-reason"
        queued = queue_verify(
            self.store,
            self.source["id"],
            "fixture",
            source_version(self.source),
            1,
            request_id,
        )
        self.assertEqual(
            self._run_operation(queued["operation_id"])["status"], "COMPLETED"
        )
        path = (
            f"/profiles/fixture/company-sources/{self.source['id']}"
            f"/verifications/{request_id}"
        )
        app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            operation_mode="PERSONAL",
        )
        with TestClient(app) as client:
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {
                "profile_id": "fixture",
                "source_id": self.source["id"],
                "request_id": request_id,
                "operation_id": queued["operation_id"],
                "operation_status": "COMPLETED",
                "verification_status": "ENDPOINT_UNAVAILABLE",
                "error_category": "ENDPOINT_UNAVAILABLE",
                "failure_reason": "MONITOR_FEED_CHANGED",
            })
            with self.store.engine.connect() as c:
                audit = c.execute(select(m.audit).where(
                    m.audit.c.entity_id == self.source["id"],
                    m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                    m.audit.c.payload["request_id"].as_string() == request_id,
                )).mappings().one()
                operation = dict(c.execute(select(m.operations).where(
                    m.operations.c.id == queued["operation_id"],
                )).mappings().one())
                _, spec = _validated_verify_authority(c, operation)
                self.assertEqual(set(_read_verify_receipt(c, operation, spec)), {
                    "source_id", "operation_id", "profile_id", "request_id",
                    "status", "error_code",
                })
            original = copy.deepcopy(audit["payload"])
            unknown = copy.deepcopy(original)
            unknown["failure_reason"] = "SYNTHETIC_PRIVATE_DETAIL"
            legacy = copy.deepcopy(original)
            legacy.pop("failure_reason")
            malformed = copy.deepcopy(original)
            malformed["failure_reason"] = "https://private.example/x?token=secret"
            for mutation, expected_status in (
                (unknown, 200),
                (legacy, 200),
                (malformed, 409),
            ):
                with self.store.engine.begin() as c:
                    c.execute(update(m.audit).where(
                        m.audit.c.id == audit["id"],
                    ).values(payload=mutation))
                checked = client.get(path)
                self.assertEqual(checked.status_code, expected_status, checked.text)
                if expected_status == 200:
                    body = checked.json()
                    self.assertNotIn("failure_reason", body)
                    self.assertEqual(body, {
                        "profile_id": "fixture",
                        "source_id": self.source["id"],
                        "request_id": request_id,
                        "operation_id": queued["operation_id"],
                        "operation_status": "COMPLETED",
                        "verification_status": "ENDPOINT_UNAVAILABLE",
                        "error_category": "ENDPOINT_UNAVAILABLE",
                    })
                    self.assertNotIn("SYNTHETIC_PRIVATE_DETAIL", checked.text)
                else:
                    self.assertNotIn("private.example", checked.text)
                    self.assertNotIn("secret", checked.text)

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
        self.assertFalse(declaration["same_origin_declaration_verified"])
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
        self.assertTrue(declaration["same_origin_declaration_verified"])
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
        self.assertFalse(declaration["same_origin_declaration_verified"])
        self.assertEqual(
            declaration["verification"]["precedence_tier"],
            "PUBLIC_STRUCTURED_JSON",
        )
        self.assertEqual(declaration["verification"]["precedence_order"], 4)
        self.assertEqual(
            declaration["verification"]["reasons"],
            ["RESPONSE_MEDIA_TYPE_MISMATCH"],
        )

    def test_verify_and_refresh_downgrade_when_external_documentation_fetch_fails(self):
        operations = (
            (
                "COMPANY_SOURCE_VERIFIED",
                lambda: queue_verify(
                    self.store,
                    self.source["id"],
                    "fixture",
                    source_version(self.source),
                    1,
                    "verify-docs-fetch-failure",
                ),
            ),
            (
                "COMPANY_SOURCE_REFRESHED",
                lambda: queue_refresh(self.store, self.source["id"], "fixture"),
            ),
        )
        for action, queue in operations:
            with self.subTest(action=action):
                queued = queue()
                result = self._run_operation(
                    queued["operation_id"],
                    documentation_failure=PublicFetchError("ROBOTS_DENIED"),
                )
                self.assertEqual(result["status"], "COMPLETED", result)

                declaration = self._latest_audit_payload(action)["feed_declaration"]
                self.assertFalse(declaration["endpoint_documentation_verified"])
                self.assertTrue(declaration["same_origin_declaration_verified"])
                self.assertFalse(declaration["external_documentation_verified"])
                self.assertEqual(
                    declaration["external_documentation_url"], self.documentation_url
                )
                self.assertEqual(
                    declaration["verification"]["status"], "COMPANY_DECLARED"
                )
                self.assertEqual(
                    declaration["verification"]["precedence_tier"],
                    "PUBLIC_STRUCTURED_JSON",
                )
                self.assertEqual(
                    declaration["verification"]["precedence_order"], 4
                )
                self.assertEqual(
                    declaration["verification"]["reasons"],
                    ["EXTERNAL_DOCUMENTATION_UNVERIFIED"],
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
        self.assertFalse(declaration["endpoint_documentation_verified"])
        self.assertTrue(declaration["same_origin_declaration_verified"])
        self.assertEqual(
            declaration["verification"]["status"], "COMPANY_DECLARED")
        self.assertEqual(declaration["verification"]["observed_media_type"], "JSON_FEED")

    def _valid_declaration(self):
        return {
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
        }

    def _valid_external_declaration(self):
        declaration = copy.deepcopy(self._valid_declaration())
        declaration.update({
            "same_origin_declaration_verified": True,
            "external_documentation_url": self.documentation_url,
            "external_documentation_verified": True,
        })
        declaration["verification"].update({
            "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
            "external_documentation_url": self.documentation_url,
            "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
            "external_documentation_redirect_chain": [
                self.documentation_url, self.documentation_url,
            ],
        })
        return declaration

    def test_validator_rejects_invalid_tiers_orders_and_nested_strings(self):
        self.assertTrue(_valid_feed_declaration_receipt(self._valid_declaration()))

        def mutated(fn):
            sample = copy.deepcopy(self._valid_declaration())
            fn(sample)
            return sample

        invalid_cases = [
            ("arbitrary tier", mutated(lambda d: d["verification"].update(precedence_tier="ARBITRARY_TIER"))),
            ("oversized tier", mutated(lambda d: d["verification"].update(precedence_tier="X" * 500))),
            ("negative order", mutated(lambda d: d["verification"].update(precedence_order=-1))),
            ("zero order", mutated(lambda d: d["verification"].update(precedence_order=0))),
            ("out of range order", mutated(lambda d: d["verification"].update(precedence_order=99))),
            ("tier order mismatch", mutated(lambda d: d["verification"].update(
                precedence_tier="DOCUMENTED_PUBLIC_FEED", precedence_order=3))),
            ("bool order", mutated(lambda d: d["verification"].update(precedence_order=True))),
            ("unbounded verification basis", mutated(lambda d: d["verification"].update(basis="B" * 500))),
            ("unknown verification basis", mutated(lambda d: d["verification"].update(basis="UNKNOWN"))),
            ("unbounded observed media type", mutated(lambda d: d["verification"].update(observed_media_type="M" * 500))),
            ("unknown observed media type", mutated(lambda d: d["verification"].update(observed_media_type="TEXT_HTML"))),
            ("unbounded observed format", mutated(lambda d: d["verification"].update(observed_format="F" * 500))),
            ("unknown observed format", mutated(lambda d: d["verification"].update(observed_format="CSV"))),
            ("unknown reason", mutated(lambda d: d.update(
                endpoint_documentation_verified=False,
                verification={**d["verification"], "status": "UNVERIFIED",
                              "precedence_tier": "PUBLIC_STRUCTURED_JSON", "precedence_order": 4,
                              "reasons": ["ARBITRARY_REASON"]}))),
            ("too many reasons", mutated(lambda d: d.update(
                endpoint_documentation_verified=False,
                verification={**d["verification"], "status": "UNVERIFIED",
                              "precedence_tier": "PUBLIC_STRUCTURED_JSON", "precedence_order": 4,
                              "reasons": ["RESPONSE_MEDIA_TYPE_MISMATCH"] * 32}))),
            ("extra verification key", mutated(lambda d: d["verification"].update(extra={"nested": "value"}))),
            ("extra declaration key", mutated(lambda d: d.update(extra="unexpected"))),
            ("verified with lower tier", mutated(lambda d: d["verification"].update(
                precedence_tier="RSS_ATOM", precedence_order=3))),
            ("verified with reasons", mutated(lambda d: d["verification"].update(
                reasons=["RESPONSE_MEDIA_TYPE_MISMATCH"]))),
            ("verified without format", mutated(lambda d: d["verification"].pop("observed_format"))),
            ("unverified with documented tier", mutated(lambda d: (
                d.update(endpoint_documentation_verified=False),
                d["verification"].update(status="UNVERIFIED", reasons=["RESPONSE_MEDIA_TYPE_MISMATCH"])))),
            ("unverified without reasons", mutated(lambda d: (
                d.update(endpoint_documentation_verified=False),
                d["verification"].update(status="UNVERIFIED", precedence_tier="RSS_ATOM",
                                         precedence_order=3, reasons=[])))),
            ("invalid declaration media type", mutated(lambda d: d.update(media_type="text/html"))),
            ("invalid declaration basis", mutated(lambda d: d.update(basis="UNKNOWN_BASIS"))),
            ("oversized page url", mutated(lambda d: d.update(page_url="https://employer.example/" + "a" * 2000))),
        ]
        for label, candidate in invalid_cases:
            with self.subTest(label=label):
                self.assertFalse(_valid_feed_declaration_receipt(candidate))

    def test_validator_requires_intact_allowlisted_external_documentation_redirect_evidence(self):
        valid = self._valid_external_declaration()
        self.assertTrue(_valid_feed_declaration_receipt(valid))

        def mutated(fn):
            sample = copy.deepcopy(valid)
            fn(sample)
            return sample

        invalid_cases = [
            ("missing redirect chain", mutated(lambda d: d["verification"].pop(
                "external_documentation_redirect_chain"))),
            ("null redirect chain", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=None))),
            ("string redirect chain", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=self.documentation_url))),
            ("empty redirect chain", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=[]))),
            ("oversized redirect chain", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=[self.documentation_url] * 13))),
            ("off-list redirect hop", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=[
                    self.documentation_url,
                    "https://docs.greenhouse.io/job-board.html",
                    self.documentation_url,
                ]))),
            ("chain start mismatch", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=[
                    "https://docs.github.com/en/rest/activity/feeds",
                    self.documentation_url,
                ]))),
            ("chain end mismatch", mutated(lambda d: d["verification"].update(
                external_documentation_redirect_chain=[
                    self.documentation_url,
                    "https://docs.github.com/en/rest/activity/feeds",
                ]))),
            ("missing proof url", mutated(lambda d: d["verification"].pop(
                "external_documentation_url"))),
            ("mismatched proof url", mutated(lambda d: d["verification"].update(
                external_documentation_url="https://docs.github.com/en/rest/activity/feeds"))),
            ("wrong proof basis", mutated(lambda d: d["verification"].update(
                external_documentation_basis="NONE"))),
            ("missing declaration proof url", mutated(lambda d: d.update(
                external_documentation_url=None))),
            ("malformed external verified flag", mutated(lambda d: d.update(
                external_documentation_verified="yes"))),
            ("unconfirmed same-origin declaration", mutated(lambda d: d.update(
                same_origin_declaration_verified=False))),
            ("control character in intermediate redirect hop", mutated(
                lambda d: d["verification"].update(
                    external_documentation_redirect_chain=[
                        self.documentation_url,
                        "https://docs.github.com/en/rest/activity/feeds\n",
                        self.documentation_url,
                    ],
                ))),
            ("control character in final redirect hop and proof url", mutated(
                lambda d: d["verification"].update(
                    external_documentation_redirect_chain=[
                        self.documentation_url,
                        "https://docs.github.com/en/rest/activity/feeds\n",
                    ],
                    external_documentation_url=(
                        "https://docs.github.com/en/rest/activity/feeds\n"
                    ),
                ))),
        ]
        for label, candidate in invalid_cases:
            with self.subTest(label=label):
                self.assertFalse(_valid_feed_declaration_receipt(candidate))

    def test_verify_and_refresh_receipt_readers_reject_tampered_feed_declaration(self):
        # Verify receipt path
        verify_q = queue_verify(
            self.store, self.source["id"], "fixture",
            source_version(self.source), 1, "verify-tamper-check",
        )
        self.assertEqual(self._run_operation(verify_q["operation_id"])["status"], "COMPLETED")
        with self.store.engine.begin() as c:
            row = c.execute(select(m.audit).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string() == "verify-tamper-check",
            )).mappings().one()
            tampered = copy.deepcopy(row["payload"])
            tampered["feed_declaration"]["verification"]["precedence_order"] = -5
            c.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=tampered))
            op = dict(c.execute(select(m.operations).where(
                m.operations.c.id == verify_q["operation_id"])).mappings().one())
            _, spec = _validated_verify_authority(c, op)
            self.assertIsNone(_read_verify_receipt(c, op, spec))

        # Refresh receipt path
        refresh_q = queue_refresh(self.store, self.source["id"], "fixture")
        self.assertEqual(self._run_operation(refresh_q["operation_id"])["status"], "COMPLETED")
        with self.store.engine.begin() as c:
            row = c.execute(select(m.audit).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_REFRESHED",
                m.audit.c.payload["operation_id"].as_string() == refresh_q["operation_id"],
            )).mappings().one()
            tampered = copy.deepcopy(row["payload"])
            tampered["feed_declaration"]["verification"]["precedence_tier"] = "EVIL_TIER"
            tampered["feed_declaration"]["verification"]["basis"] = "X" * 500
            c.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=tampered))
            op = dict(c.execute(select(m.operations).where(
                m.operations.c.id == refresh_q["operation_id"])).mappings().one())
            valid, observation = _refresh_receipt_observation(tampered, op, dict(self.source))
            self.assertFalse(valid)
            self.assertIsNone(observation)
            self.assertFalse(company_refresh_saved(c, op))

    def test_verify_and_refresh_receipt_readers_reject_external_receipt_missing_redirect_chain(self):
        verify_q = queue_verify(
            self.store,
            self.source["id"],
            "fixture",
            source_version(self.source),
            1,
            "verify-missing-redirect-proof",
        )
        self.assertEqual(
            self._run_operation(verify_q["operation_id"])["status"], "COMPLETED"
        )
        with self.store.engine.begin() as c:
            row = c.execute(select(m.audit).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string()
                == "verify-missing-redirect-proof",
            )).mappings().one()
            tampered = copy.deepcopy(row["payload"])
            tampered["feed_declaration"]["verification"].pop(
                "external_documentation_redirect_chain"
            )
            c.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=tampered))
            op = dict(c.execute(select(m.operations).where(
                m.operations.c.id == verify_q["operation_id"])).mappings().one())
            _, spec = _validated_verify_authority(c, op)
            self.assertIsNone(_read_verify_receipt(c, op, spec))

        refresh_q = queue_refresh(self.store, self.source["id"], "fixture")
        self.assertEqual(
            self._run_operation(refresh_q["operation_id"])["status"], "COMPLETED"
        )
        with self.store.engine.begin() as c:
            row = c.execute(select(m.audit).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_REFRESHED",
                m.audit.c.payload["operation_id"].as_string() == refresh_q["operation_id"],
            )).mappings().one()
            tampered = copy.deepcopy(row["payload"])
            tampered["feed_declaration"]["verification"].pop(
                "external_documentation_redirect_chain"
            )
            c.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=tampered))
            op = dict(c.execute(select(m.operations).where(
                m.operations.c.id == refresh_q["operation_id"])).mappings().one())
            valid, observation = _refresh_receipt_observation(tampered, op, dict(self.source))
            self.assertFalse(valid)
            self.assertIsNone(observation)
            self.assertFalse(company_refresh_saved(c, op))
