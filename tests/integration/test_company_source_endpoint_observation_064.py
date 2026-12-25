"""MJ-REQ-064 endpoint observation persistence for refresh and flywheel discovery.

Only synthetic in-process fixtures are used. No external provider is contacted,
no application is submitted and no enrollment authority is granted.
"""
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.ats_detection.detector import (
    ATSDetectionAdvisory, detect_ats,
)
from services.ats_detection.observations import (
    ROLE_DISCOVERY_JOB_FEED, ROLE_JOB_FEED_ENDPOINT, ROLE_REFRESH_JOB_FEED,
    consume_verify_observation_advisory,
)
from services.audit_history import record_company_source_enrolled
from services.company_discovery.flywheel import (
    discover_company_source, read_discovery_endpoint_observation,
)
from services.company_discovery.monitoring import (
    configure_monitoring, queue_refresh, read_refresh_endpoint_observation,
    source_version,
)
from services.company_discovery.public_client import HTTPStatusError
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.operations import company_refresh_saved
from workers.tasks import execute_operation
from workers.dispatch import enqueue_operation


class _RefreshFixtureClient:
    """Source-only synthetic transport with an exact page allowlist."""

    fixture_only = True
    bounded_redirects = True

    def __init__(self, website, check, total_timeout, *, policy=None, reserve_rate=None):
        self.website = website
        self.check = check
        self.urls = []
        self.pages = {}
        self.final_urls = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def close(self):
        return None

    def get(self, url):
        self.check()
        if url not in self.pages:
            raise AssertionError("unselected URL requested")
        self.urls.append(url)
        status, content_type, body = self.pages[url]
        request = httpx.Request("GET", url)
        if status >= 400:
            raise HTTPStatusError(status, final_url=url, redirect_count=0)
        return httpx.Response(status, text=body,
                              headers={"content-type": content_type},
                              request=httpx.Request("GET", self.final_urls.get(url, url)),
                              history=())


class CompanySourceRefreshEndpointObservation064Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'refresh.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(id="verify-search", profile_id="fixture",
            name="Verification fixture", enabled=True, source_ids=[]))
        self.env = dict(MJOBS_DATABASE_URL=self.store.url,
            MJOBS_OPERATION_MODE="PERSONAL",
            MJOBS_REDIS_URL="redis://127.0.0.1:1/0",
            MJOBS_OUTPUT_DIR=str(self.root / "out"))
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.feed_status = 200
        self.feed_final_url = None
        self.clients = []

    def _configure_source(self, origin, career_path, feed_path):
        self.origin = origin
        self.career_url = origin + career_path
        self.feed_url = origin + feed_path
        self.job_url = origin + "/acme/jobs/1"
        self.company_id = identity("public-company-origin", self.origin)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies,
                   dict(id=self.company_id, name="Verify Employer", domain=""))
        self.source = upsert_company_job_source(self.store, company_id=self.company_id,
            provider="json_feed", tenant_identifier=self.company_id,
            career_url=self.career_url, public_api_url=self.feed_url,
            collection_strategy="PUBLIC_JSON", enabled=True,
            discovered_automatically=True, confidence=.45)
        with self.store.engine.begin() as connection:
            record_company_source_enrolled(connection, "fixture", self.company_id,
                                           self.source["id"])
        configure_monitoring(self.store, self.source["id"], source_version(self.source), 0, 3600)
        self.career_html = (
            '<link rel="alternate" type="application/feed+json" '
            f'href="{feed_path}">'
        )

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _client_pages(self):
        feed = json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [
            {"id": "fixture-job", "title": "Fixture Engineer",
             "content_text": "Synthetic source fixture posting",
             "url": self.job_url},
        ]})
        return {
            self.career_url: (200, "text/html", self.career_html),
            self.feed_url: (self.feed_status, "application/feed+json", feed),
            self.job_url: (200, "text/html", "<h1>Fixture Engineer</h1>"),
        }

    def run_refresh(self):
        queued = queue_refresh(self.store, self.source["id"], "fixture")

        def make_client(*args, **kwargs):
            client = _RefreshFixtureClient(*args, **kwargs)
            client.pages = self._client_pages()
            if self.feed_final_url is not None:
                client.final_urls[self.feed_url] = self.feed_final_url
            self.clients.append(client)
            return client

        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.monitoring.PublicCompanyClient",
                side_effect=make_client):
            result = execute_operation(queued["operation_id"])
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_REFRESHED",
                m.audit.c.payload["operation_id"].as_string()
                == queued["operation_id"])).scalar_one_or_none()
        return queued, result, receipt

    def operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def test_ordinary_refresh_persists_scoped_endpoint_observation(self):
        queued, result, receipt = self.run_refresh()
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertIsNotNone(receipt)
        observation = receipt["ats_endpoint_observation"]
        self.assertEqual(observation, {
            "version": 1,
            "role": ROLE_REFRESH_JOB_FEED,
            "company_source_id": self.source["id"],
            "company_id": self.company_id,
            "profile_id": "fixture",
            "operation_id": queued["operation_id"],
            "source_version": source_version(self.source),
            "monitoring_revision": 1,
            "provider": "workable",
            "signal": "FETCHED_URL",
            "advisory": True,
        })
        self.assertEqual(self.clients[0].urls,
                         [self.career_url, self.feed_url, self.job_url])
        serialized = json.dumps(observation).casefold()
        for forbidden in ("cookie", "authorization", "headers", "body", "query",
                          "userinfo", "acme", "jobs.json", "careers_url",
                          "response_text", "tenant", "enrollment"):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn("ats_endpoint_observation", result)
        self.assertEqual(read_refresh_endpoint_observation(
            self.store, self.source["id"], queued["operation_id"]), observation)
        operation = self.operation(queued["operation_id"])
        with self.store.engine.connect() as connection:
            self.assertTrue(company_refresh_saved(connection, operation))
        detection = detect_ats(self.feed_url)
        before = (detection.status, detection.provider, detection.confidence,
                  detection.visible_careers_url, detection.evidence, detection.candidates,
                  detection.application_supported, detection.tenant,
                  detection.authoritative_enrollment)
        advisory = consume_verify_observation_advisory(
            observation, detection,
            expected_role=ROLE_REFRESH_JOB_FEED,
            expected_binding={
                "company_source_id": self.source["id"],
                "company_id": self.company_id,
                "profile_id": "fixture",
                "operation_id": queued["operation_id"],
                "source_version": source_version(self.source),
                "monitoring_revision": 1,
            })
        self.assertEqual(advisory, ATSDetectionAdvisory(provider="workable"))
        self.assertEqual((detection.status, detection.provider, detection.confidence,
                          detection.visible_careers_url, detection.evidence,
                          detection.candidates, detection.application_supported,
                          detection.tenant, detection.authoritative_enrollment), before)

    def test_tampered_refresh_observations_are_rejected_by_readback_and_recovery(self):
        queued, result, receipt = self.run_refresh()
        self.assertEqual(result["status"], "COMPLETED", result)
        operation = self.operation(queued["operation_id"])
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_REFRESHED",
                m.audit.c.payload["operation_id"].as_string()
                == queued["operation_id"])).mappings().one())
        mutations = (
            lambda value: value.update(version=True),
            lambda value: value.update(role=ROLE_JOB_FEED_ENDPOINT),
            lambda value: value.update(provider="greenhouse"),
            lambda value: value.update(signal="NETWORK_ENDPOINT"),
            lambda value: value.update(advisory=False),
            lambda value: value.update(url=self.feed_url),
            lambda value: value.update(profile_id="foreign-profile"),
            lambda value: value.update(operation_id="foreign-operation"),
            lambda value: value.update(company_source_id="foreign-source"),
            lambda value: value.update(company_id="foreign-company"),
            lambda value: value.update(source_version="b" * 64),
            lambda value: value.update(monitoring_revision=2),
            lambda value: value.update(monitoring_revision=None),
            lambda value: value.pop("profile_id"),
        )
        expected_binding = {
            "company_source_id": self.source["id"],
            "company_id": self.company_id,
            "profile_id": "fixture",
            "operation_id": queued["operation_id"],
            "source_version": source_version(self.source),
            "monitoring_revision": 1,
        }
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                tampered = copy.deepcopy(original["payload"])
                mutate(tampered["ats_endpoint_observation"])
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == original["id"]).values(payload=tampered))
                with self.assertRaisesRegex(ValueError, "MONITOR_REFRESH_RECEIPT_INVALID"):
                    read_refresh_endpoint_observation(
                        self.store, self.source["id"], queued["operation_id"])
                with self.store.engine.connect() as connection:
                    self.assertFalse(company_refresh_saved(connection, operation))
                    self.assertIsNone(consume_verify_observation_advisory(
                        tampered["ats_endpoint_observation"], detect_ats(self.feed_url),
                        expected_role=ROLE_REFRESH_JOB_FEED,
                        expected_binding=expected_binding))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=original["payload"]))
        self.assertEqual(read_refresh_endpoint_observation(
            self.store, self.source["id"], queued["operation_id"]),
            receipt["ats_endpoint_observation"])

    def test_failed_refresh_feed_persists_no_observation(self):
        self.feed_status = 503
        queued, result, receipt = self.run_refresh()
        self.assertIsNone(receipt)
        self.assertNotEqual(result["status"], "COMPLETED", result)
        with self.store.engine.connect() as connection:
            actions = set(connection.execute(select(m.audit.c.action).where(
                m.audit.c.entity_id == self.source["id"])).scalars())
        self.assertNotIn("COMPANY_SOURCE_REFRESHED", actions)
        self.assertIn("COMPANY_SOURCE_REFRESH_FAILED", actions)
        with self.assertRaisesRegex(ValueError, "MONITOR_REFRESH_RECEIPT_NOT_FOUND"):
            read_refresh_endpoint_observation(
                self.store, self.source["id"], queued["operation_id"])

    def test_refresh_feed_url_mismatch_persists_no_observation(self):
        self.feed_final_url = self.origin + "/acme/other.json"
        queued, result, receipt = self.run_refresh()
        self.assertIsNone(receipt)
        self.assertNotEqual(result["status"], "COMPLETED", result)
        with self.assertRaisesRegex(ValueError, "MONITOR_REFRESH_RECEIPT_NOT_FOUND"):
            read_refresh_endpoint_observation(
                self.store, self.source["id"], queued["operation_id"])

    def test_markup_only_and_generic_career_pages_persist_no_observation(self):
        for index, career_html in enumerate((
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
            '<h1>Careers</h1>'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
        )):
            with self.subTest(career_html=career_html[:20]):
                if index:
                    self.tearDown()
                    self.setUp()
                # A custom-domain career page never becomes fetched-URL evidence
                # even when static markup names a known ATS provider.
                self._configure_source("https://verify.example", "/careers", "/jobs.json")
                self.career_html = career_html
                queued, result, receipt = self.run_refresh()
                self.assertEqual(result["status"], "COMPLETED", result)
                self.assertIsNotNone(receipt)
                self.assertNotIn("ats_endpoint_observation", receipt)
                self.assertIsNone(read_refresh_endpoint_observation(
                    self.store, self.source["id"], queued["operation_id"]))


class CompanySourceDiscoveryEndpointObservation064Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'flywheel.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    class _FixtureTransport:
        fixture_only = True
        bounded_redirects = True

        def __init__(self, pages):
            self.pages = pages
            self.urls = []

        def allowed(self, url):
            return url in self.pages

        def get(self, url):
            self.urls.append(url)
            return self.pages[url]

        def close(self):
            return None

    def _page(self, url, text, content_type="text/html"):
        return SimpleNamespace(
            url=url, text=text, headers={"content-type": content_type},
            status_code=200, history=(), content=text.encode(),
        )

    def _workable_pages(self):
        origin = "https://apply.workable.com"
        career_url = origin + "/acme"
        feed_url = origin + "/acme/jobs.json"
        pages = {
            career_url: self._page(
                career_url,
                '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'),
            feed_url: self._page(feed_url, json.dumps({
                "version": "https://jsonfeed.org/version/1.1",
                "items": [{"id": "workable-job", "title": "Workable Engineer",
                           "content_text": "Synthetic source fixture posting",
                           "url": origin + "/acme/jobs/1"}],
            }), "application/feed+json"),
        }
        return origin, career_url, feed_url, pages

    def _run_discovery(self, pages, *, candidate_website, operation_id="discover-op-1",
                       profile_id="fixture"):
        client = self._FixtureTransport(pages)
        profile_version = (self.store.profile(profile_id)["version"]
                           if profile_id else None)
        return discover_company_source(
            self.store,
            {"company_name": "Workable Employer", "company_website": candidate_website},
            client,
            profile_id=profile_id,
            profile_version=profile_version,
            operation_id=operation_id,
        ), client

    def _insert_operation(self, operation_id, company_id, params, *,
                          last_attempt_at="2000-01-01T00:00:00+00:00",
                          completed_at=None):
        completed_at = completed_at or datetime.now(timezone.utc).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="COMPANY_DISCOVER", entity_id=company_id,
                params=params, state="COMPLETED", attempt_count=1,
                last_attempt_at=last_attempt_at, completed_at=completed_at,
                updated_at=completed_at))
            connection.execute(m.audit.insert().values(
                id=identity("operation-attempt-started", operation_id, 1),
                entity_id=operation_id, action="OPERATION_ATTEMPT_STARTED",
                payload={"attempt_count": 1}, timestamp=last_attempt_at))

    def _operation_params(self, *, company_name="Workable Employer",
                          company_website="https://apply.workable.com/acme", **extra):
        return {
            "profile_id": "fixture",
            "candidate": {"company_name": company_name,
                          "company_website": company_website},
            **extra,
        }

    def test_flywheel_discovery_persists_scoped_endpoint_observation(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        result, client = self._run_discovery(
            pages, candidate_website="https://apply.workable.com/acme",
            operation_id="discover-op-workable")
        self.assertEqual(result["endpoint"], feed_url)
        self.assertEqual(client.urls, [career_url, feed_url])
        source_id = result["company_source_id"]
        company_id = result["company"]["company_id"]
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == company_id,
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string()
                == source_id)).scalar_one()
        with self.store.engine.connect() as connection:
            source_row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id)).mappings().one())
        observation = receipt["ats_endpoint_observation"]
        self.assertEqual(observation, {
            "version": 1,
            "role": ROLE_DISCOVERY_JOB_FEED,
            "company_source_id": source_id,
            "company_id": company_id,
            "profile_id": "fixture",
            "operation_id": "discover-op-workable",
            "source_version": source_version(source_row),
            "monitoring_revision": None,
            "provider": "workable",
            "signal": "FETCHED_URL",
            "advisory": True,
        })
        serialized = json.dumps(observation).casefold()
        for forbidden in ("cookie", "authorization", "headers", "body", "query",
                          "userinfo", "acme", "jobs.json", "careers_url",
                          "response_text", "tenant", "enrollment"):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn("ats_endpoint_observation", result)
        self.assertEqual(receipt["operation_id"], "discover-op-workable")
        self._insert_operation("discover-op-workable", company_id,
                               self._operation_params())
        self.assertEqual(read_discovery_endpoint_observation(self.store, source_id),
                         observation)
        with self.store.engine.connect() as connection:
            self.assertFalse(any("ats_endpoint_observation" in {
                key for key in (row["payload"] if isinstance(row["payload"], dict) else {})
            } for row in connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == source_id)).mappings()))
        detection = detect_ats(feed_url)
        before = (detection.status, detection.provider, detection.confidence,
                  detection.visible_careers_url, detection.evidence, detection.candidates,
                  detection.application_supported, detection.tenant,
                  detection.authoritative_enrollment)
        self.assertEqual(consume_verify_observation_advisory(
            observation, detection,
            expected_role=ROLE_DISCOVERY_JOB_FEED,
            expected_binding={
                "company_source_id": source_id,
                "company_id": company_id,
                "profile_id": "fixture",
                "operation_id": "discover-op-workable",
                "source_version": source_version(source_row),
                "monitoring_revision": None,
            }), ATSDetectionAdvisory(provider="workable"))
        self.assertEqual((detection.status, detection.provider, detection.confidence,
                          detection.visible_careers_url, detection.evidence,
                          detection.candidates, detection.application_supported,
                          detection.tenant, detection.authoritative_enrollment), before)

    def test_tampered_discovery_observations_are_rejected_by_readback_and_consumer(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        result, _ = self._run_discovery(
            pages, candidate_website="https://apply.workable.com/acme",
            operation_id="discover-op-tamper")
        source_id = result["company_source_id"]
        company_id = result["company"]["company_id"]
        self._insert_operation("discover-op-tamper", company_id,
                               self._operation_params())
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string()
                == source_id)).mappings().one())
        observation = original["payload"]["ats_endpoint_observation"]
        with self.store.engine.connect() as connection:
            source_row = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id)).mappings().one())
        mutations = (
            lambda value: value.update(version=True),
            lambda value: value.update(role=ROLE_REFRESH_JOB_FEED),
            lambda value: value.update(provider="greenhouse"),
            lambda value: value.update(signal="NETWORK_ENDPOINT"),
            lambda value: value.update(advisory=False),
            lambda value: value.update(url=feed_url),
            lambda value: value.update(profile_id="foreign-profile"),
            lambda value: value.update(operation_id="foreign-operation"),
            lambda value: value.update(operation_id=["foreign-operation"]),
            lambda value: value.update(operation_id={"id": "foreign-operation"}),
            lambda value: value.update(operation_id=7),
            lambda value: value.update(operation_id=True),
            lambda value: value.update(operation_id=None),
            lambda value: value.update(operation_id=""),
            lambda value: value.update(operation_id=" foreign-operation"),
            lambda value: value.update(company_source_id="foreign-source"),
            lambda value: value.update(company_id="foreign-company"),
            lambda value: value.update(source_version="b" * 64),
            lambda value: value.update(monitoring_revision=1),
            lambda value: value.pop("advisory"),
        )
        expected_binding = {
            "company_source_id": source_id,
            "company_id": company_id,
            "profile_id": "fixture",
            "operation_id": "discover-op-tamper",
            "source_version": source_version(source_row),
            "monitoring_revision": None,
        }
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                tampered = copy.deepcopy(original["payload"])
                mutate(tampered["ats_endpoint_observation"])
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == original["id"]).values(payload=tampered))
                with self.assertRaisesRegex(
                        ValueError, "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"):
                    read_discovery_endpoint_observation(self.store, source_id)
                self.assertIsNone(consume_verify_observation_advisory(
                    tampered["ats_endpoint_observation"], detect_ats(feed_url),
                    expected_role=ROLE_DISCOVERY_JOB_FEED,
                    expected_binding=expected_binding))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=original["payload"]))
        self.assertEqual(read_discovery_endpoint_observation(self.store, source_id),
                         observation)

    def test_explicit_null_and_tampered_receipt_bindings_are_rejected(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        result, _ = self._run_discovery(
            pages, candidate_website="https://apply.workable.com/acme",
            operation_id="discover-op-null")
        source_id = result["company_source_id"]
        company_id = result["company"]["company_id"]
        self._insert_operation("discover-op-null", company_id,
                               self._operation_params())
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string()
                == source_id)).mappings().one())
        variants = (
            (lambda payload: payload.update(ats_endpoint_observation=None),
             "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"),
            (lambda payload: payload.update(ats_endpoint_observation=[]),
             "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"),
            (lambda payload: payload.pop("ats_endpoint_observation"),
             "COMPANY_SOURCE_DISCOVERY_RECEIPT_INVALID"),
            (lambda payload: payload.pop("operation_id"),
             "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"),
            (lambda payload: payload.update(operation_id="discover-op-other"),
             "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"),
        )
        for index, (mutate, message) in enumerate(variants):
            with self.subTest(variant=index):
                tampered = copy.deepcopy(original["payload"])
                mutate(tampered)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == original["id"]).values(payload=tampered))
                with self.assertRaisesRegex(ValueError, message):
                    read_discovery_endpoint_observation(self.store, source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=original["payload"]))
        self.assertEqual(
            read_discovery_endpoint_observation(self.store, source_id),
            original["payload"]["ats_endpoint_observation"])

    def test_substituted_operations_and_foreign_monitoring_source_are_rejected(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        result, _ = self._run_discovery(
            pages, candidate_website="https://apply.workable.com/acme",
            operation_id="discover-op-bound")
        source_id = result["company_source_id"]
        company_id = result["company"]["company_id"]
        self._insert_operation("discover-op-bound", company_id,
                               self._operation_params())
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string()
                == source_id)).mappings().one())
        substitutes = (
            ("discover-op-substitute", {"profile_id": "fixture"},
             "2000-01-01T00:00:00+00:00", None),
            ("discover-op-foreign-source",
             self._operation_params(monitoring_source_id="foreign-source",
                                    monitoring_revision=1),
             "2000-01-01T00:00:00+00:00", None),
            ("discover-op-missing-request",
             self._operation_params(discovery_request_id="missing-request"),
             "2000-01-01T00:00:00+00:00", None),
        )
        for operation_id, params, last_attempt_at, completed_at in substitutes:
            self._insert_operation(operation_id, company_id, params,
                                   last_attempt_at=last_attempt_at,
                                   completed_at=completed_at)
            with self.subTest(operation_id=operation_id):
                tampered = copy.deepcopy(original["payload"])
                tampered["operation_id"] = operation_id
                tampered["ats_endpoint_observation"]["operation_id"] = operation_id
                if operation_id == "discover-op-foreign-source":
                    tampered["ats_endpoint_observation"]["monitoring_revision"] = 1
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == original["id"]).values(payload=tampered))
                with self.assertRaisesRegex(
                        ValueError, "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"):
                    read_discovery_endpoint_observation(self.store, source_id)
        self._insert_operation("discover-op-valid-clone", company_id,
                               self._operation_params())
        clone_tampered = copy.deepcopy(original["payload"])
        clone_tampered["ats_endpoint_observation"]["operation_id"] = "discover-op-valid-clone"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=clone_tampered))
        with self.assertRaisesRegex(
                ValueError, "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"):
            read_discovery_endpoint_observation(self.store, source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=original["payload"]))
        self.assertEqual(
            read_discovery_endpoint_observation(self.store, source_id),
            original["payload"]["ats_endpoint_observation"])

    def test_substitution_of_both_operation_ids_with_overlapping_window_is_rejected(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        result, _ = self._run_discovery(
            pages, candidate_website="https://apply.workable.com/acme",
            operation_id="discover-op-original")
        source_id = result["company_source_id"]
        company_id = result["company"]["company_id"]
        self._insert_operation("discover-op-original", company_id,
                               self._operation_params())
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string()
                == source_id)).mappings().one())
            links = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_ENDPOINT_BOUND",
                m.audit.c.entity_id == "discover-op-original")).mappings()]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["payload"]["receipt_sha256"],
                         hashlib.sha256(json.dumps(
                             original["payload"], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest())
        self._insert_operation("discover-op-overlap", company_id,
                               self._operation_params())
        tampered = copy.deepcopy(original["payload"])
        tampered["operation_id"] = "discover-op-overlap"
        tampered["ats_endpoint_observation"]["operation_id"] = "discover-op-overlap"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=tampered))
        with self.assertRaisesRegex(
                ValueError, "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"):
            read_discovery_endpoint_observation(self.store, source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"]).values(payload=original["payload"]))
        self.assertEqual(read_discovery_endpoint_observation(self.store, source_id),
                         original["payload"]["ats_endpoint_observation"])
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.delete().where(
                m.audit.c.id == links[0]["id"]))
        with self.assertRaisesRegex(
                ValueError, "COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID"):
            read_discovery_endpoint_observation(self.store, source_id)

    def test_discovery_without_operation_or_profile_scope_persists_no_observation(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        for candidate_website, operation_id, profile_id in (
            ("https://apply.workable.com/acme", None, "fixture"),
            ("https://apply.workable.com/acme", "discover-op-no-profile", None),
        ):
            with self.subTest(operation_id=operation_id, profile_id=profile_id):
                self.tearDown()
                self.setUp()
                result, _ = self._run_discovery(
                    pages, candidate_website=candidate_website,
                    operation_id=operation_id, profile_id=profile_id)
                with self.store.engine.connect() as connection:
                    receipt = connection.execute(select(m.audit.c.payload).where(
                        m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                        m.audit.c.payload["company_source_id"].as_string()
                        == result["company_source_id"])).scalar_one()
                self.assertNotIn("ats_endpoint_observation", receipt)
                self.assertIsNone(read_discovery_endpoint_observation(
                    self.store, result["company_source_id"]))

    def test_markup_only_discovery_persists_no_endpoint_observation(self):
        origin = "https://employer.example"
        feed_url = origin + "/jobs.xml"
        pages = {
            origin + "/": self._page(origin + "/",
                '<h1>Employer Example</h1><a href="/careers">Careers</a>'),
            origin + "/careers": self._page(origin + "/careers",
                '<link rel="preconnect" href="https://boards.greenhouse.io">'
                '<link rel="alternate" type="application/rss+xml" '
                'title="Jobs" href="/jobs.xml">'),
            feed_url: self._page(feed_url,
                '<?xml version="1.0"?><rss version="2.0"><channel>'
                '<item><title>Systems Analyst</title>'
                f'<link>{origin}/jobs/1</link></item></channel></rss>',
                "application/rss+xml"),
        }
        result, _ = self._run_discovery(
            pages, candidate_website=origin + "/", operation_id="discover-op-markup")
        self.assertEqual(result["endpoint"], feed_url)
        self._insert_operation("discover-op-markup",
                               result["company"]["company_id"],
                               self._operation_params(
                                   company_name="Employer Example",
                                   company_website=origin + "/"))
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["company_source_id"].as_string()
                == result["company_source_id"])).scalar_one()
        self.assertNotIn("ats_endpoint_observation", receipt)
        self.assertIsNone(read_discovery_endpoint_observation(
            self.store, result["company_source_id"]))

    def test_real_claim_path_discovery_readback_does_not_require_equal_claim_clocks(self):
        origin, career_url, feed_url, pages = self._workable_pages()
        company_id = identity("https://apply.workable.com/acme")
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies,
                   dict(id=company_id, name="Workable Employer", domain=""))
        operation_id = enqueue_operation(self.store, "COMPANY_DISCOVER", company_id, {
            "candidate": {"company_name": "Workable Employer",
                          "company_website": "https://apply.workable.com/acme"},
            "fetch_mode": "FIXTURE",
            "trigger_reason": "USER_ADDED_COMPANY",
            "profile_id": "fixture",
            "profile_version": self.store.profile("fixture")["version"],
        })

        def make_client(*args, **kwargs):
            return self._FixtureTransport(pages)

        env = dict(MJOBS_DATABASE_URL=self.store.url,
                   MJOBS_OPERATION_MODE="FIXTURE",
                   MJOBS_MOCK_ORIGIN=origin,
                   MJOBS_OUTPUT_DIR=str(self.root / "out"))
        with patch.dict(os.environ, env), patch(
                "workers.tasks.MockClient", side_effect=make_client):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == company_id)).mappings().one()
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
            attempts = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation_id,
                m.audit.c.action == "OPERATION_ATTEMPT_STARTED")).mappings()]
        self.assertIsNotNone(operation["last_attempt_at"])
        self.assertIsNotNone(operation["completed_at"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["payload"]["attempt_count"], 1)
        observation = read_discovery_endpoint_observation(self.store, source["id"])
        self.assertIsNotNone(observation)
        self.assertEqual(observation["operation_id"], operation_id)
        self.assertEqual(observation["role"], ROLE_DISCOVERY_JOB_FEED)
        self.assertEqual(observation["provider"], "workable")


if __name__ == "__main__":
    unittest.main()
