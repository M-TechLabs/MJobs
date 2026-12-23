"""A completed Verify career-page GET yields only source-scoped ATS advice.

The controlled in-process fixture client serves only the already-admitted career
page and configured feed. The positive source is itself a recognized public ATS
URL; no additional ATS endpoint or external provider is fetched.
"""
import copy
from datetime import datetime, timezone
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.audit_history import record_company_source_enrolled
from services.company_discovery.monitoring import (
    _previous_verify_failure_count, configure_monitoring, queue_verify,
    read_verify_status, source_version,
)
from services.company_discovery.public_client import HTTPStatusError, PublicCompanyClient
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from services.ats_detection.detector import detect_ats, fetched_url_advisory
from services.ats_detection.detector import ATSDetectionAdvisory
from services.ats_detection.observations import (
    ROLE_CAREER_PAGE, ROLE_JOB_FEED_ENDPOINT,
    consume_verify_observation_advisory,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


_FIXTURE_ORIGIN = "https://verify.example"


class _LoopbackFixtureClient:
    """Source-only synthetic transport with an exact page allowlist."""

    fixture_only = True
    bounded_redirects = True

    def __init__(self, website, check, total_timeout, *, policy=None, reserve_rate=None):
        self.website = website
        self.check = check
        self.urls = []
        self.pages = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def close(self):
        if callable(getattr(self, "close_action", None)):
            self.close_action()
        return None

    def get(self, url):
        self.check()
        if url not in {self.career_url, self.feed_url}:
            raise AssertionError("unselected URL requested")
        self.urls.append(url)
        status, content_type, body = self.pages[url]
        request = httpx.Request("GET", url)
        if status >= 400:
            raise HTTPStatusError(status, final_url=url, redirect_count=0)
        return httpx.Response(status, text=body, headers={"content-type": content_type},
                              request=request, history=())


class CompanySourceFetchObservation064Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(id="verify-search", profile_id="fixture",
            name="Verification fixture", enabled=True, source_ids=[]))
        self._configure_source(_FIXTURE_ORIGIN)
        self.env = dict(MJOBS_DATABASE_URL=self.store.url,
            MJOBS_OPERATION_MODE="PERSONAL",
            MJOBS_REDIS_URL="redis://127.0.0.1:1/0",
            MJOBS_OUTPUT_DIR=str(self.root / "out"))
        self.career_html = (
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        )
        self.fixture_clients = []

    def _configure_source(self, origin, career_path="/careers", feed_path="/jobs.json"):
        self.origin = origin
        self.career_url = origin + career_path
        self.feed_url = origin + feed_path
        self.company_id = identity("public-company-origin", origin)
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

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def queue(self, request_id):
        return queue_verify(self.store, self.source["id"], "fixture",
            source_version(self.source), 1, request_id)

    def run_verify(self, request_id):
        queued = self.queue(request_id)

        def make_client(*args, **kwargs):
            client = _LoopbackFixtureClient(*args, **kwargs)
            career_status = getattr(self, "career_status", 200)
            feed_status = getattr(self, "feed_status", 200)
            feed_json = json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [
                {"id": "fixture-job", "title": "Fixture Engineer",
                 "content_text": "Synthetic source fixture posting",
                 "url": self.career_url + "/jobs/1"},
            ]})
            client.pages = {
                self.career_url: (career_status, "text/html", self.career_html),
                self.feed_url: (feed_status, "application/feed+json", feed_json),
            }
            client.career_url = self.career_url
            client.feed_url = self.feed_url
            client.close_action = getattr(self, "close_action", None)
            self.fixture_clients.append(client)
            return client

        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.monitoring.PublicCompanyClient", side_effect=make_client):
            result = execute_operation(queued["operation_id"])
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string() == request_id)).scalar_one_or_none()
        return queued, result, receipt

    def run_verify_with_request_once(self, request_id, request_once):
        queued = self.queue(request_id)
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once", request_once):
            result = execute_operation(queued["operation_id"])
        with self.store.engine.connect() as connection:
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string() == request_id)).scalar_one_or_none()
        return queued, result, receipt

    def expire_verify_cooldown(self):
        # Keep sequential streak tests deterministic without waiting 300 seconds.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFY_REQUEST").values(
                    timestamp=datetime(2000, 1, 1, tzinfo=timezone.utc)))

    def test_actual_workable_response_url_produces_exact_scoped_advisory(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.assertEqual(self.career_url, "https://apply.workable.com/acme")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        queued, result, receipt = self.run_verify("ats-observation-workable-final-url")
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertIsNotNone(receipt)
        observation = receipt["ats_observation"]
        self.assertEqual(observation, {
            "version": 1,
            "role": "VERIFY_CAREER_PAGE",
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
        self.assertEqual(self.fixture_clients[0].urls, [self.career_url, self.feed_url])
        serialized = json.dumps(observation).casefold()
        for forbidden in ("cookie", "authorization", "headers", "body", "query", "userinfo",
                          "careers_url", "response_text", "tenant", "enrollment"):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn("ats_observation", result)

    def test_actual_fetched_workable_feed_endpoint_records_scoped_observation_and_advice(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        queued, result, receipt = self.run_verify("ats-observation-workable-feed-endpoint")
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertIsNotNone(receipt)
        self.assertEqual(self.fixture_clients[0].urls, [self.career_url, self.feed_url])
        endpoint_observation = receipt["ats_endpoint_observation"]
        self.assertEqual(endpoint_observation, {
            "version": 1,
            "role": ROLE_JOB_FEED_ENDPOINT,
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
        self.assertEqual(receipt["ats_observation"]["role"], ROLE_CAREER_PAGE)
        serialized = json.dumps(endpoint_observation).casefold()
        for forbidden in ("cookie", "authorization", "headers", "body", "query",
                          "userinfo", "acme", "jobs.json", "careers_url",
                          "response_text", "tenant", "enrollment"):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn("ats_endpoint_observation", result)
        detection = detect_ats(self.feed_url)
        before = (detection.status, detection.provider, detection.confidence,
                  detection.visible_careers_url, detection.evidence, detection.candidates,
                  detection.application_supported, detection.tenant,
                  detection.authoritative_enrollment)
        advisory = consume_verify_observation_advisory(
            endpoint_observation, detection,
            expected_role=ROLE_JOB_FEED_ENDPOINT,
            expected_binding={
                "company_source_id": self.source["id"],
                "company_id": self.company_id,
                "profile_id": "fixture",
                "operation_id": queued["operation_id"],
                "source_version": source_version(self.source),
                "monitoring_revision": 1,
            },
        )
        self.assertEqual(advisory, ATSDetectionAdvisory(provider="workable"))
        self.assertEqual((detection.status, detection.provider, detection.confidence,
                          detection.visible_careers_url, detection.evidence,
                          detection.candidates, detection.application_supported,
                          detection.tenant, detection.authoritative_enrollment), before)
        self.assertIsNone(consume_verify_observation_advisory(
            endpoint_observation, detection, expected_role=ROLE_CAREER_PAGE))
        self.assertIsNone(consume_verify_observation_advisory(
            endpoint_observation, detect_ats("https://boards.greenhouse.io/acme")))
        self.assertIsNone(consume_verify_observation_advisory(
            endpoint_observation, detection,
            expected_binding={"profile_id": "foreign-profile"}))
        tampered = dict(endpoint_observation, url="https://apply.workable.com/acme/jobs.json")
        self.assertIsNone(consume_verify_observation_advisory(tampered, detection))

    def test_same_origin_redirected_feed_is_consumed_with_url_only_review_evidence(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        redirect_target = "https://apply.workable.com/acme/current-jobs.json"
        feed_json = json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [
            {"id": "redirected-fixture-job", "title": "Fixture Engineer",
             "content_text": "Synthetic source fixture posting",
             "url": self.career_url + "/jobs/1"},
        ]})
        requested = []
        robots_url = "https://apply.workable.com/robots.txt"

        def request_once(_client, url, _deadline):
            requested.append(url)
            if url == robots_url:
                return httpx.Response(404, request=httpx.Request("GET", url))
            if url == self.career_url:
                return httpx.Response(200, text=self.career_html,
                    headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
            if url == self.feed_url:
                return httpx.Response(302, headers={"location": redirect_target},
                    request=httpx.Request("GET", url))
            if url == redirect_target:
                return httpx.Response(200, text=feed_json,
                    headers={"content-type": "application/feed+json"},
                    request=httpx.Request("GET", url))
            raise AssertionError(f"unexpected fixture request: {url}")

        queued, result, receipt = self.run_verify_with_request_once(
            "ats-observation-same-origin-feed-redirect", request_once)

        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(receipt["result"], "ENDPOINT_AVAILABLE")
        self.assertTrue(receipt["ats_endpoint_redirected"])
        self.assertEqual(receipt["consecutive_verification_failures"], 0)
        self.assertEqual(receipt["ats_endpoint_observation"]["provider"], "workable")
        status = read_verify_status(self.store, "fixture", self.source["id"],
                                    "ats-observation-same-origin-feed-redirect")
        self.assertEqual(status["verification_status"], "ENDPOINT_AVAILABLE")
        self.assertIsNone(status["error_category"])
        serialized = json.dumps(receipt).casefold()
        self.assertNotIn("current-jobs.json", serialized)
        self.assertNotIn("jobs.json", serialized)
        self.assertEqual(requested, [robots_url, self.career_url, self.feed_url, redirect_target])
        with self.store.engine.connect() as connection:
            current = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source["id"])).mappings().one()
        self.assertEqual(current["endpoint"], self.feed_url)
        self.assertEqual(self.store.count("canonical_jobs"), 0)

    def test_one_failure_is_unavailable_two_failures_changed_and_success_resets(self):
        self.career_html = "<html>feed declaration temporarily missing</html>"

        first = self.run_verify("ats-verify-feed-failure-1")[2]
        self.assertEqual(first["result"], "ENDPOINT_UNAVAILABLE")
        self.assertEqual(first["error_code"], "ENDPOINT_UNAVAILABLE")
        self.assertEqual(first["consecutive_verification_failures"], 1)
        self.assertEqual(first["failure_reason"], "MONITOR_FEED_CHANGED")
        with self.store.engine.connect() as connection:
            current_spec = {
                "source_version": first["source_version"],
                "monitoring_revision": first["monitoring_revision"],
                "profile_id": first["profile_id"],
            }
            self.assertEqual(_previous_verify_failure_count(connection, self.source["id"], current_spec), 1)
            changed_spec = {**current_spec, "source_version": "different-source-version"}
            self.assertEqual(_previous_verify_failure_count(connection, self.source["id"], changed_spec), 0)
            changed_revision = {**current_spec, "monitoring_revision": current_spec["monitoring_revision"] + 1}
            self.assertEqual(_previous_verify_failure_count(connection, self.source["id"], changed_revision), 0)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string() == "ats-verify-feed-failure-1")).one()
            legacy_payload = dict(row.payload)
            legacy_payload.pop("consecutive_verification_failures")
            connection.execute(update(m.audit).where(m.audit.c.id == row.id).values(
                payload=legacy_payload))
        interleaved_id = identity("test-interleaved-verify-profile", self.source["id"])
        with self.store.engine.begin() as connection:
            self.assertEqual(_previous_verify_failure_count(connection, self.source["id"], current_spec), 1)
            other_profile = dict(first, profile_id="other-profile", result="ENDPOINT_AVAILABLE",
                                 error_code=None, consecutive_verification_failures=0)
            connection.execute(m.audit.insert().values(
                id=interleaved_id,
                entity_id=self.source["id"], action="COMPANY_SOURCE_VERIFIED",
                payload=other_profile, timestamp=datetime.now(timezone.utc)))
        with self.store.engine.connect() as connection:
            visible = connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == interleaved_id,
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED")).scalar_one_or_none()
            self.assertEqual(visible, interleaved_id)
            self.assertEqual(_previous_verify_failure_count(connection, self.source["id"], current_spec), 1)

        self.expire_verify_cooldown()
        second = self.run_verify("ats-verify-feed-failure-2")[2]
        self.assertEqual(second["result"], "ENDPOINT_CHANGED")
        self.assertEqual(second["error_code"], "MONITOR_FEED_CHANGED")
        self.assertEqual(second["consecutive_verification_failures"], 2)
        second_status = read_verify_status(self.store, "fixture", self.source["id"],
                                           "ats-verify-feed-failure-2")
        self.assertEqual(second_status["verification_status"], "ENDPOINT_CHANGED")
        self.assertEqual(second_status["error_category"], "MONITOR_FEED_CHANGED")
        self.assertEqual(second["failure_reason"], "MONITOR_FEED_CHANGED")

        self.expire_verify_cooldown()
        third = self.run_verify("ats-verify-feed-failure-3")[2]
        self.assertEqual(third["result"], "ENDPOINT_CHANGED")
        self.assertEqual(third["consecutive_verification_failures"], 2)

        self.career_html = '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        self.expire_verify_cooldown()
        success = self.run_verify("ats-verify-feed-recovery")[2]
        self.assertEqual(success["result"], "ENDPOINT_AVAILABLE")
        self.assertEqual(success["consecutive_verification_failures"], 0)

        self.career_html = "<html>feed declaration missing again</html>"
        self.expire_verify_cooldown()
        after_reset = self.run_verify("ats-verify-feed-failure-after-reset")[2]
        self.assertEqual(after_reset["result"], "ENDPOINT_UNAVAILABLE")
        self.assertEqual(after_reset["consecutive_verification_failures"], 1)

    def test_cross_origin_feed_redirect_is_rejected_without_following(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        robots_url = "https://apply.workable.com/robots.txt"
        requested = []

        def request_once(_client, url, _deadline):
            requested.append(url)
            if url == robots_url:
                return httpx.Response(404, request=httpx.Request("GET", url))
            if url == self.career_url:
                return httpx.Response(200, text=self.career_html,
                    headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
            if url == self.feed_url:
                return httpx.Response(302,
                    headers={"location": "https://external.example/jobs.json"},
                    request=httpx.Request("GET", url))
            raise AssertionError(f"unsafe redirect was followed: {url}")

        first = self.run_verify_with_request_once(
            "ats-observation-cross-origin-redirect-1", request_once)[2]
        self.assertEqual(first["result"], "ENDPOINT_UNAVAILABLE")
        self.assertEqual(first["consecutive_verification_failures"], 1)
        self.expire_verify_cooldown()
        second = self.run_verify_with_request_once(
            "ats-observation-cross-origin-redirect-2", request_once)[2]
        self.assertEqual(second["result"], "ENDPOINT_CHANGED")
        self.assertEqual(second["error_code"], "MONITOR_FEED_CHANGED")
        self.assertEqual(second["consecutive_verification_failures"], 2)
        self.assertEqual(requested.count("https://external.example/jobs.json"), 0)

    def test_feed_redirect_loop_is_rejected_without_repeating_request(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        robots_url = "https://apply.workable.com/robots.txt"
        requested = []

        def request_once(_client, url, _deadline):
            requested.append(url)
            if url == robots_url:
                return httpx.Response(404, request=httpx.Request("GET", url))
            if url == self.career_url:
                return httpx.Response(200, text=self.career_html,
                    headers={"content-type": "text/html"}, request=httpx.Request("GET", url))
            if url == self.feed_url:
                return httpx.Response(302, headers={"location": "/acme/jobs.json"},
                    request=httpx.Request("GET", url))
            raise AssertionError(f"redirect loop repeated or unexpected URL: {url}")

        receipt = self.run_verify_with_request_once(
            "ats-observation-feed-loop", request_once)[2]
        self.assertEqual(receipt["result"], "ENDPOINT_UNAVAILABLE")
        self.assertEqual(receipt["failure_reason"], "REDIRECT_LOOP")
        self.assertEqual(receipt["consecutive_verification_failures"], 1)
        self.assertEqual(requested.count(self.feed_url), 1)

    def test_failed_feed_endpoint_fetch_clears_both_observations(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        self.feed_status = 503
        _, result, receipt = self.run_verify("ats-observation-feed-failed")
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(receipt["result"], "ENDPOINT_UNAVAILABLE")
        self.assertNotIn("ats_observation", receipt)
        self.assertNotIn("ats_endpoint_observation", receipt)
        self.assertEqual(self.fixture_clients[0].urls, [self.career_url, self.feed_url])

    def test_receipt_without_any_observation_reads_neutrally(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        queued, _, receipt = self.run_verify("ats-observation-legacy-both-removed")
        self.assertIn("ats_observation", receipt)
        self.assertIn("ats_endpoint_observation", receipt)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string()
                == "ats-observation-legacy-both-removed")).one()
            legacy_payload = dict(row.payload)
            legacy_payload.pop("ats_observation")
            legacy_payload.pop("ats_endpoint_observation")
            connection.execute(update(m.audit).where(m.audit.c.id == row.id).values(
                payload=legacy_payload))
        status = read_verify_status(self.store, "fixture", self.source["id"],
                                    "ats-observation-legacy-both-removed")
        self.assertEqual(status["verification_status"], "ENDPOINT_AVAILABLE")
        self.assertEqual(status["operation_id"], queued["operation_id"])
        self.assertNotIn("ats_observation", status)
        self.assertNotIn("ats_endpoint_observation", status)

    def test_tampered_endpoint_observations_are_rejected_by_verify_readback(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        request_id = "ats-observation-tampered-endpoint"
        self.run_verify(request_id)
        with self.store.engine.connect() as connection:
            original = connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string() == request_id)).one()
        mutations = (
            lambda value: value.update(provider="greenhouse"),
            lambda value: value.update(role=ROLE_CAREER_PAGE),
            lambda value: value.update(signal="NETWORK_ENDPOINT"),
            lambda value: value.update(advisory=False),
            lambda value: value.update(url="https://apply.workable.com/acme/jobs.json"),
            lambda value: value.pop("profile_id"),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                tampered = dict(original.payload)
                endpoint = dict(tampered["ats_endpoint_observation"])
                mutate(endpoint)
                tampered["ats_endpoint_observation"] = endpoint
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.audit).where(
                        m.audit.c.id == original.id).values(payload=tampered))
                with self.assertRaisesRegex(ValueError, "MONITOR_VERIFY_RESULT_INVALID"):
                    read_verify_status(self.store, "fixture", self.source["id"], request_id)

    def test_fetched_url_sidecar_does_not_change_detector_classification(self):
        detection = detect_ats("https://apply.workable.com/acme")
        original = (detection.status, detection.provider, detection.confidence,
                    detection.evidence, detection.candidates,
                    detection.authoritative_enrollment, detection.application_supported)
        advisory = fetched_url_advisory(detection)
        self.assertEqual((detection.status, detection.provider, detection.confidence,
                          detection.evidence, detection.candidates,
                          detection.authoritative_enrollment, detection.application_supported), original)
        self.assertIsNotNone(advisory)
        self.assertEqual((advisory.provider, advisory.signal, advisory.advisory),
                         ("workable", "FETCHED_URL", True))

    def test_markup_network_endpoint_cannot_become_fetched_url_advisory(self):
        detection = detect_ats("https://verify.example/careers",
            '<link rel="preconnect" href="https://boards.greenhouse.io">')
        self.assertIn("NETWORK_ENDPOINT", detection.evidence)
        self.assertIsNone(fetched_url_advisory(detection))

    def test_redirect_loop_with_workday_path_is_rejected_without_advisory(self):
        self.career_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        )
        # A redirect back to the original careers URL is a loop. The Workday
        # path must not become a trusted signal from an incomplete fetch.
        self.assertEqual(self.career_url, self.origin + "/careers")
        robots_url = self.origin + "/robots.txt"
        workday_url = self.origin + "/wday/cxs/employer/jobs"
        requests = []
        def request_once(client, url, deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            if url == robots_url:
                return httpx.Response(404, request=request)
            if url == self.career_url:
                return httpx.Response(302, headers={"location": "/wday/cxs/employer/jobs"},
                                      request=request)
            if url == workday_url:
                return httpx.Response(302, headers={"location": "/careers"}, request=request)
            if url == self.feed_url:
                return httpx.Response(200, text=feed_json,
                    headers={"content-type": "application/feed+json"}, request=request)
            raise AssertionError("unexpected transport request")

        detections = []

        def capture_detection(*args, **kwargs):
            result = detect_ats(*args, **kwargs)
            detections.append((args, kwargs, result))
            return result

        with patch("services.company_discovery.monitoring.detect_ats",
                   side_effect=capture_detection):
            queued, result, receipt = self.run_verify_with_request_once(
                "ats-observation-redirect-history-only", request_once)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(receipt["result"], "ENDPOINT_UNAVAILABLE")
        self.assertEqual(receipt["consecutive_verification_failures"], 1)
        self.assertEqual(detections, [])
        self.assertNotIn("ats_observation", receipt)
        self.assertNotIn("ats_endpoint_observation", receipt)
        self.assertEqual(requests, [robots_url, self.career_url, workday_url])
        self.assertEqual(self.fixture_clients, [])
        self.assertNotIn("ats_observation", result)
        self.assertNotIn("ats_endpoint_observation", result)

    def test_legacy_verify_receipt_without_observation_reads_neutrally(self):
        self._configure_source("https://apply.workable.com", "/acme", "/acme/jobs.json")
        self.career_html = '<link rel="alternate" type="application/feed+json" href="/acme/jobs.json">'
        queued, _, receipt = self.run_verify("ats-observation-legacy-receipt")
        self.assertIn("ats_observation", receipt)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.audit.c.id, m.audit.c.payload).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED",
                m.audit.c.payload["request_id"].as_string() == "ats-observation-legacy-receipt")).one()
            legacy_payload = dict(row.payload)
            legacy_payload.pop("ats_observation")
            connection.execute(update(m.audit).where(m.audit.c.id == row.id).values(
                payload=legacy_payload))
        status = read_verify_status(self.store, "fixture", self.source["id"],
                                    "ats-observation-legacy-receipt")
        self.assertEqual(status["verification_status"], "ENDPOINT_AVAILABLE")
        self.assertEqual(status["operation_id"], queued["operation_id"])
        self.assertNotIn("ats_observation", status)

    def _assert_no_observation_for_markup(self, request_id, html):
        self.career_html = html
        _, result, receipt = self.run_verify(request_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["result"], "ENDPOINT_AVAILABLE")
        self.assertEqual(self.fixture_clients[0].urls, [self.career_url, self.feed_url])
        self.assertNotIn("ats_observation", receipt)
        self.assertNotIn("ats_endpoint_observation", receipt)
        self.assertNotIn("ats_observation", result)
        self.assertNotIn("ats_endpoint_observation", result)

    def test_unvisited_greenhouse_markup_link_has_no_observation(self):
        self.assertIn("boards.greenhouse.io", self.career_html)
        self._assert_no_observation_for_markup(
            "ats-observation-unvisited-link", self.career_html)
        self.assertNotIn("boards.greenhouse.io", self.fixture_clients[0].urls)

    def test_generic_career_markup_has_no_observation(self):
        self._assert_no_observation_for_markup(
            "ats-observation-generic",
            '<h1>Careers</h1><link rel="alternate" type="application/feed+json" href="/jobs.json">')

    def test_ambiguous_career_markup_reaches_verify_without_observation(self):
        self._assert_no_observation_for_markup(
            "ats-observation-ambiguous",
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="preconnect" href="https://jobs.lever.co">'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">')

    def test_failed_career_get_has_no_observation(self):
        self.career_status = 503
        _, result, receipt = self.run_verify("ats-observation-failed")
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(receipt["result"], "ENDPOINT_UNAVAILABLE")
        self.assertNotIn("ats_observation", receipt)
        self.assertNotIn("ats_endpoint_observation", receipt)
        self.assertEqual(self.fixture_clients[0].urls, [self.career_url])

    def test_foreign_profile_scope_is_blocked_without_observation(self):
        queued = self.queue("ats-observation-foreign")
        with self.store.engine.begin() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == queued["operation_id"])).mappings().one())
            params = dict(operation["params"])
            params["profile_ids"] = ["foreign-profile"]
            connection.execute(update(m.operations).where(
                m.operations.c.id == queued["operation_id"]).values(params=params))
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.monitoring.PublicCompanyClient",
                side_effect=AssertionError("foreign scope fetched")):
            result = execute_operation(queued["operation_id"])
        self.assertIn(result["status"], {"BLOCKED", "FAILED"})
        self.assertEqual(self.fixture_clients, [])
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED")).all(), [])

    def test_stale_source_snapshot_is_blocked_before_fixture_selection(self):
        queued = self.queue("ats-observation-stale")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == self.source["id"]).values(
                    endpoint=self.origin + "/stale.json"))
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.monitoring.PublicCompanyClient",
                side_effect=AssertionError("stale source fetched")):
            result = execute_operation(queued["operation_id"])
        self.assertIn(result["status"], {"BLOCKED", "FAILED"})
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED")).all(), [])

    def test_expired_operation_lease_after_fetch_has_no_observation(self):
        queued = self.queue("ats-observation-lease-expired")

        def expire_lease():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == queued["operation_id"]).values(
                        lease_expires_at="2000-01-01T00:00:00+00:00"))

        self.close_action = expire_lease
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.monitoring.PublicCompanyClient",
                side_effect=lambda *args, **kwargs: self._make_fixture_client(*args, **kwargs)):
            result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "OWNERSHIP_EXPIRED")
        self.assertEqual(self.fixture_clients[0].urls, [self.career_url, self.feed_url])
        with self.store.engine.connect() as connection:
            self.assertIsNone(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_VERIFIED")).scalar_one_or_none())

    def _make_fixture_client(self, *args, **kwargs):
        client = _LoopbackFixtureClient(*args, **kwargs)
        career_status = getattr(self, "career_status", 200)
        feed_status = getattr(self, "feed_status", 200)
        feed_json = json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [
            {"id": "fixture-job", "title": "Fixture Engineer",
             "content_text": "Synthetic source fixture posting",
             "url": self.career_url + "/jobs/1"},
        ]})
        client.pages = {
            self.career_url: (career_status, "text/html", self.career_html),
            self.feed_url: (feed_status, "application/feed+json", feed_json),
        }
        client.career_url = self.career_url
        client.feed_url = self.feed_url
        client.close_action = getattr(self, "close_action", None)
        self.fixture_clients.append(client)
        return client


if __name__ == "__main__":
    unittest.main()
