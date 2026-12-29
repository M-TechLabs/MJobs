"""Per-profile discovery policy controls durable company-discovery intake."""
import copy
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, event, select, text, update

from packages.domain.profile import JobPreferences
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.requests import (
    approve_discovery_request,
    record_discovery_request,
)
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE
from workers.dispatch import _pending_operations
from workers.operations import claim


from tests.integration.verified_company_fixture import confirmed_company_name
class CompanyDiscoveryPolicyTests(unittest.TestCase):
    def test_profile_preferences_have_safe_defaults_and_validate_thresholds(self):
        defaults = JobPreferences().model_dump()["company_discovery"]
        self.assertEqual(defaults, {
            "company_discovery_enabled": True,
            "minimum_match_for_discovery": 60,
            "priority_match_for_discovery": 80,
            "max_new_company_discoveries_per_hour": 12,
            "company_search_approval": None,
            "employer_verification": {"version": 1, "mode": "DISABLED", "activation_id": None},
            "lever_employer_verification": {"version": 1, "mode": "DISABLED", "activation_id": None},
        })
        configured = JobPreferences.model_validate({"company_discovery": {
            "company_discovery_enabled": False,
            "minimum_match_for_discovery": 72,
            "priority_match_for_discovery": 91,
            "max_new_company_discoveries_per_hour": 4,
        }})
        self.assertEqual(configured.company_discovery.minimum_match_for_discovery, 72)
        for invalid in (
            {"minimum_match_for_discovery": 91, "priority_match_for_discovery": 90},
            {"minimum_match_for_discovery": 101},
            {"max_new_company_discoveries_per_hour": 0},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                JobPreferences.model_validate({"company_discovery": invalid})

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-company-discovery-policy-")
        self.root = Path(self.temp.name)
        self.store = self._new_store()
        self.store.bind_workspace_mode("PERSONAL")
        self.source = configure_source(self.store, "policy-example")
        self.save_profile()

    def _new_store(self):
        store = Store(f"sqlite:///{(self.root / 'policy.db').as_posix()}")
        store.migrate()
        return store

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def save_profile(self, **policy):
        profile = copy.deepcopy(PROFILE)
        profile["preferences"] = {
            **profile.get("preferences", {}),
            "company_discovery": {
                "company_discovery_enabled": True,
                "minimum_match_for_discovery": 60,
                "priority_match_for_discovery": 80,
                "max_new_company_discoveries_per_hour": 12,
                **policy,
            },
        }
        self.store.save_profile(profile)
        return self.store.profile("fixture")

    def collect(self, source=None, raw=None):
        def response(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [raw or RAW]})
            tenant = request.url.path.split("/")[3]
            return httpx.Response(200, json={"name": f"Example Employer {tenant}"})
        return collect_source(
            self.store, source or self.source, "fixture",
            transport=httpx.MockTransport(response),
        )

    def monitored_direct_source(self, company_id, domain):
        from services.company_discovery.domains import record_company_domain
        from services.company_discovery.monitoring import configure_monitoring, source_version
        from services.company_discovery.sources import upsert_company_job_source
        from services.discovery.search_profiles import save_search_profile

        save_search_profile(self.store, dict(
            id="all-source-monitoring", profile_id="fixture", name="All sources", source_ids=[]))
        record_company_domain(self.store, company_id, domain,
            "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"])
        source = upsert_company_job_source(
            self.store, company_id=company_id, provider="rss", tenant_identifier=company_id,
            career_url=f"https://{domain}/careers", feed_url=f"https://{domain}/feed",
            collection_strategy="RSS", enabled=True, discovered_automatically=True,
            confidence=0.9, last_success="2026-11-24T12:00:00+00:00")
        monitor = configure_monitoring(self.store, source["id"], source_version(source), 0, 3600)
        return source, monitor

    def assert_fresh_priority_request_admitted(self, job_id, company_source_id):
        with self.store.engine.begin() as connection:
            request_id = record_discovery_request(
                connection, job_id, self.store.profile("fixture"), is_new_company=False,
            )
            self.assertIsNotNone(request_id)
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one())
            self.assertIn("HIGH_MATCH_JOB", request["reasons"])
            self.assertEqual(request["company_source_id"], company_source_id)
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id))

    def test_parked_intent_rebinds_to_current_version_of_same_profile(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        self.assertEqual(original["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(original["operation_id"])
        self.assertIsNone(original["authorization"])

        updated_profile = self.save_profile(
            minimum_match_for_discovery=55, priority_match_for_discovery=96,
        )
        self.assertNotEqual(updated_profile["version"], original["profile_version"])
        with self.store.engine.begin() as connection:
            self.assertEqual(record_discovery_request(
                connection, original["trigger_job_id"], updated_profile,
                explicit_reason="USER_PREFERRED_COMPANY",
            ), original["id"])
        with self.store.engine.connect() as connection:
            renewed = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == original["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED",
            )).scalars().all()
        self.assertEqual(renewed["profile_id"], original["profile_id"])
        self.assertEqual(renewed["profile_version"], updated_profile["version"])
        self.assertEqual(renewed["revision"], original["revision"] + 1)
        self.assertEqual(renewed["created_at"], original["created_at"])
        self.assertEqual(renewed["source_snapshot"], original["source_snapshot"])
        self.assertEqual(renewed["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(renewed["operation_id"])
        self.assertEqual(renewed["domain_evidence"], [])
        self.assertEqual(len(audit), 1)

        with self.store.engine.begin() as connection:
            record_discovery_request(
                connection, original["trigger_job_id"], updated_profile,
                explicit_reason="USER_PREFERRED_COMPANY",
            )
        with self.store.engine.connect() as connection:
            repeated = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            repeat_audit_count = len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == original["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED",
            )).scalars().all())
        self.assertEqual(repeated["revision"], renewed["revision"])
        self.assertEqual(repeat_audit_count, 1)

    def test_different_profile_cannot_rebind_or_add_reasons_to_parked_intent(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())

        other = copy.deepcopy(PROFILE)
        other.update(id="other-synthetic", name="Other Synthetic", email="other@example.invalid")
        self.store.save_profile(other)
        with self.store.engine.begin() as connection:
            incoming = record_discovery_request(
                connection, original["trigger_job_id"], self.store.profile("other-synthetic"),
                explicit_reason="USER_PREFERRED_COMPANY",
            )
        self.assertIsNone(incoming)
        with self.store.engine.connect() as connection:
            retained = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        for key in ("profile_id", "profile_version", "revision", "candidate_id", "trigger_job_id",
                    "reasons", "highest_match_score", "created_at", "state", "operation_id"):
            self.assertEqual(retained[key], original[key], key)

    def test_stale_profile_snapshot_cannot_create_new_intent(self):
        self.collect()
        stale_profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
        self.save_profile(priority_match_for_discovery=97)
        with self.store.engine.begin() as connection:
            result = record_discovery_request(
                connection, request["trigger_job_id"], stale_profile,
                explicit_reason="USER_PREFERRED_COMPANY",
            )
        self.assertIsNone(result)
        self.assertEqual(self.store.count("company_discovery_requests"), 0)

    def test_stale_profile_snapshot_cannot_restore_previous_request_version(self):
        self.collect()
        stale_profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        active_profile = self.save_profile(priority_match_for_discovery=97)
        with self.store.engine.begin() as connection:
            record_discovery_request(connection, original["trigger_job_id"], active_profile,
                                     explicit_reason="USER_PREFERRED_COMPANY")
        with self.store.engine.connect() as connection:
            before = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        with self.store.engine.begin() as connection:
            rejected = record_discovery_request(
                connection, original["trigger_job_id"], stale_profile,
                explicit_reason="USER_PREFERRED_COMPANY",
            )
        self.assertIsNone(rejected)
        with self.store.engine.connect() as connection:
            after = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        self.assertEqual(after, before)

    def test_profile_change_never_replays_an_authorized_queued_request(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        receipt = approve_discovery_request(
            self.store, original["id"], "https://employer.example/", original["revision"],
        )
        with self.store.engine.connect() as connection:
            queued = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == receipt["operation_id"])).mappings().one())
        active_profile = self.save_profile(priority_match_for_discovery=97)
        with self.store.engine.begin() as connection:
            record_discovery_request(connection, original["trigger_job_id"], active_profile,
                                     explicit_reason="USER_PREFERRED_COMPANY")
        with self.store.engine.connect() as connection:
            retained = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            retained_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == receipt["operation_id"])).mappings().one())
        for key in ("profile_id", "profile_version", "revision", "candidate_id",
                    "authorization", "selected_website", "domain_evidence", "operation_id", "state"):
            self.assertEqual(retained[key], queued[key], key)
        self.assertEqual(retained_operation, operation)
        self.assertEqual(self.store.count("worker_operations"), 1)

    def test_profile_renewal_audit_and_binding_roll_back_together(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        active_profile = self.save_profile(priority_match_for_discovery=97)
        with self.assertRaisesRegex(RuntimeError, "synthetic rollback"):
            with self.store.engine.begin() as connection:
                record_discovery_request(connection, original["trigger_job_id"], active_profile,
                                         explicit_reason="USER_PREFERRED_COMPANY")
                raise RuntimeError("synthetic rollback")
        with self.store.engine.connect() as connection:
            unchanged = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            audits = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == original["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED",
            )).scalars().all()
        self.assertEqual(unchanged, original)
        self.assertEqual(audits, [])

        with self.store.engine.begin() as connection:
            record_discovery_request(connection, original["trigger_job_id"], active_profile,
                                     explicit_reason="USER_PREFERRED_COMPANY")
        with self.store.engine.connect() as connection:
            renewed = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        self.assertEqual(renewed["profile_version"], active_profile["version"])
        self.assertEqual(renewed["revision"], original["revision"] + 1)

    def test_disabled_policy_prevents_new_profile_discovery_requests(self):
        self.save_profile(company_discovery_enabled=False)
        self.collect()
        self.assertEqual(self.store.count("company_discovery_requests"), 0)
        persisted = self.store.profile("fixture")
        self.assertFalse(persisted["preferences"]["company_discovery"]["company_discovery_enabled"])

    def test_thresholds_control_high_priority_and_rate_limit_new_requests(self):
        self.save_profile(
            minimum_match_for_discovery=70,
            priority_match_for_discovery=90,
            max_new_company_discoveries_per_hour=1,
        )
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.profile_id == "fixture")).mappings().one())
            job_id = request["trigger_job_id"]
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=85))
            new_id = record_discovery_request(connection, job_id, self.store.profile("fixture"))
            self.assertIsNotNone(new_id)
            below_priority = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == new_id)).mappings().one())
            self.assertNotIn("HIGH_MATCH_JOB", below_priority["reasons"])
            self.assertIn("MATCH_ELIGIBLE_JOB", below_priority["reasons"])

        self.assertEqual(self.store.count("company_discovery_requests"), 1)
        # A second, independently recognized employer is held by the hourly cap.
        second_source = configure_source(self.store, "policy-second")
        second_raw = dict(RAW, id=9876, internal_job_id=9876,
                          absolute_url="https://job-boards.greenhouse.io/policy-second/jobs/9876")
        self.collect(second_source, second_raw)
        self.assertEqual(self.store.count("company_discovery_requests"), 1)

    def test_high_match_threshold_is_configurable_and_dispatch_priority_survives_review(self):
        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.profile_id == "fixture")).mappings().one())
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_id == "fixture",
            ).values(score=89))
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            below_priority_id = record_discovery_request(
                connection, request["trigger_job_id"], self.store.profile("fixture"),
                is_new_company=False,
            )
            below_priority = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == below_priority_id)).mappings().one())
            self.assertIn("MATCH_ELIGIBLE_JOB", below_priority["reasons"])
            self.assertNotIn("HIGH_MATCH_JOB", below_priority["reasons"])
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == below_priority_id))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
            request_id = record_discovery_request(
                connection, request["trigger_job_id"], self.store.profile("fixture"),
                is_new_company=False,
            )
            queued_request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one())
        self.assertIn("HIGH_MATCH_JOB", queued_request["reasons"])
        from services.company_discovery.domains import record_company_domain
        record_company_domain(self.store, request["company_id"], "employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"])
        # A reviewed domain allows discovery to queue, but never enables submission.
        with self.store.engine.begin() as connection:
            current = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one())
        receipt = approve_discovery_request(
            self.store, request_id, "https://employer.example/", current["revision"],
        )
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == receipt["operation_id"])).mappings().one()
        self.assertEqual(operation["params"]["dispatch_priority"], "HIGH")
        self.assertEqual(operation["params"]["fetch_mode"], "PUBLIC_HTTPS")

    def test_rescore_releases_high_match_request_only_after_verified_company_origin(self):
        """A score alone parks intent; current verified domain proof releases it once."""
        from fastapi.testclient import TestClient
        from unittest.mock import patch

        from apps.api.main import create_app
        from services.company_discovery.domains import record_company_domain
        from workers.tasks import execute_operation

        self.save_profile(minimum_match_for_discovery=60, priority_match_for_discovery=80)
        self.collect()
        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.profile_id == profile["id"])).mappings().one())
            match_score = connection.execute(select(m.matches.c.score).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_id == profile["id"],
                m.matches.c.profile_version == profile["version"],
            )).scalar_one()
        self.assertGreaterEqual(match_score, 80)
        self.assertIn("HIGH_MATCH_JOB", request["reasons"])
        self.assertEqual(request["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(request["operation_id"])
        self.assertEqual(self.store.count("company_domains"), 0)

        app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        database_url = self.store.url

        def rescore(request_id):
            with TestClient(app) as client:
                response = client.post("/matches", json={
                    "profile_id": profile["id"], "request_id": request_id,
                })
            self.assertEqual(response.status_code, 202, response.text)
            operation_id = response.json()["operation_id"]
            # rescore_only is the local DB path; no source collector or company
            # discovery worker is executed by this fixture.
            with patch.dict(os.environ, {
                "MJOBS_DATABASE_URL": database_url,
                "MJOBS_OPERATION_MODE": "PERSONAL",
            }):
                self.assertEqual(execute_operation(operation_id)["status"], "COMPLETED")
            return operation_id

        rescore("proof-resume-without-authority")
        reopened = Store(database_url)
        try:
            with reopened.engine.connect() as connection:
                parked = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request["id"])).mappings().one())
                company_operations = connection.execute(select(m.operations).where(
                    m.operations.c.kind == "COMPANY_DISCOVER",
                    m.operations.c.params["discovery_request_id"].as_string() == request["id"],
                )).mappings().all()
            self.assertEqual(parked["state"], "NEEDS_ORIGIN_REVIEW")
            self.assertIsNone(parked["operation_id"])
            self.assertEqual(company_operations, [])
        finally:
            reopened.engine.dispose()

        # Use the existing trusted proof writer; the source's Greenhouse label
        # and aggregator URL are deliberately not used as authority.
        record_company_domain(
            self.store, request["company_id"], "employer.example",
            "VERIFIED_EXISTING_DOMAIN", ["Synthetic independent employer evidence"],
        )
        rescore("proof-resume-after-verified-domain")
        reopened = Store(database_url)
        try:
            with reopened.engine.connect() as connection:
                promoted = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request["id"])).mappings().one())
                company_operations = [dict(row) for row in connection.execute(select(m.operations).where(
                    m.operations.c.kind == "COMPANY_DISCOVER",
                    m.operations.c.params["discovery_request_id"].as_string() == request["id"],
                )).mappings()]
                current_profile = dict(connection.execute(select(m.profiles).where(
                    m.profiles.c.id == profile["id"])).mappings().one())
            self.assertEqual(promoted["state"], "QUEUED")
            self.assertEqual(promoted["authorization"], "VERIFIED_DOMAIN")
            self.assertEqual(promoted["selected_website"], "https://employer.example/")
            self.assertEqual(promoted["profile_id"], profile["id"])
            self.assertEqual(promoted["profile_version"], current_profile["version"])
            self.assertEqual(promoted["revision"], request["revision"] + 1)
            self.assertEqual(len(company_operations), 1)
            operation = company_operations[0]
            self.assertEqual(operation["entity_id"], request["company_id"])
            self.assertEqual(operation["state"], "QUEUED")
            self.assertEqual(operation["attempt_count"], 0)
            self.assertEqual(operation["params"]["dispatch_priority"], "HIGH")
            self.assertEqual(operation["params"]["fetch_mode"], "PUBLIC_HTTPS")
            self.assertEqual(operation["params"]["discovery_request_revision"], promoted["revision"])
            self.assertEqual(operation["params"]["profile_id"], profile["id"])
            self.assertEqual(operation["params"]["profile_version"], current_profile["version"])
            from services.company_discovery.requests import authorize_discovery_request
            self.assertEqual(
                authorize_discovery_request(reopened, operation)["authorization"],
                "VERIFIED_DOMAIN",
            )
            authorized_snapshot = dict(promoted)
        finally:
            reopened.engine.dispose()

        # A second ordinary refresh may update match evidence, but cannot enqueue
        # or authorize a second company discovery for the same durable request.
        rescore("proof-resume-repeat")
        reopened = Store(database_url)
        try:
            with reopened.engine.connect() as connection:
                final_request = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request["id"])).mappings().one())
                final_operations = connection.execute(select(m.operations.c.id).where(
                    m.operations.c.kind == "COMPANY_DISCOVER",
                    m.operations.c.params["discovery_request_id"].as_string() == request["id"],
                )).scalars().all()
            self.assertEqual(final_request["operation_id"], authorized_snapshot["operation_id"])
            self.assertEqual(final_request["revision"], authorized_snapshot["revision"])
            self.assertEqual(final_operations, [authorized_snapshot["operation_id"]])
        finally:
            reopened.engine.dispose()

    def test_priority_request_requires_missing_direct_employer_source(self):
        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            company_id = request["company_id"]
            aggregator_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == request["company_source_id"])).mappings().one())
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
            queued_id = record_discovery_request(
                connection, job_id, self.store.profile("fixture"), is_new_company=False,
            )
            queued = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == queued_id)).mappings().one())
        self.assertIn("HIGH_MATCH_JOB", queued["reasons"])

        direct_source, monitor = self.monitored_direct_source(company_id, "employer.example")
        self.assertEqual(monitor["status"], "IDLE")
        self.assertTrue(monitor["enabled"])
        self.assertEqual(direct_source["company_id"], company_id)
        with self.store.engine.begin() as connection:
            retained_aggregator = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == request["company_source_id"])).mappings().one())
            self.assertEqual(retained_aggregator, aggregator_source)
            connection.execute(update(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == queued_id).values(state="DISMISSED"))
            retained_request = record_discovery_request(
                connection, job_id, self.store.profile("fixture"), is_new_company=False,
            )
            self.assertEqual(retained_request, queued_id)
            self.assertEqual(connection.execute(select(m.company_discovery_requests.c.state).where(
                m.company_discovery_requests.c.id == queued_id)).scalar_one(), "DISMISSED")
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == queued_id))
            from services.company_discovery.requests import record_discovery_requests
            record_discovery_requests(connection, [job_id], self.store.profile("fixture"))
        self.assertEqual(self.store.count("company_discovery_requests"), 0)
        for status in ("IDLE", "SCHEDULED", "HEALTHY"):
            with self.subTest(monitor_status=status), self.store.engine.begin() as connection:
                connection.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.source_id == direct_source["id"])
                    .values(status=status))
                suppressed = record_discovery_request(
                    connection, job_id, self.store.profile("fixture"), is_new_company=False,
                )
                self.assertIsNone(suppressed)
        with self.store.engine.begin() as connection:
            manual_request_id = record_discovery_request(
                connection, job_id, self.store.profile("fixture"),
                explicit_reason="USER_PREFERRED_COMPANY",
            )
            manual_request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == manual_request_id)).mappings().one())
        self.assertIn("USER_PREFERRED_COMPANY", manual_request["reasons"])
        self.assertEqual(manual_request["company_source_id"], request["company_source_id"])

    def test_preferred_company_service_coalesces_current_posting_request(self):
        self.collect()
        from services.matching.company_preferences import set_company_preference

        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == original["trigger_job_id"])).mappings().one())
            selected_candidate_id = (job["attributes"].get("source_resolution") or {}).get(
                "selected_candidate_id")
            self.assertTrue(selected_candidate_id)
            candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == selected_candidate_id)).mappings().one())
            source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == candidate["company_source_id"])).mappings().one())
            self.assertEqual(job["company_id"], original["company_id"])
            self.assertEqual(selected_candidate_id, original["candidate_id"])
            self.assertEqual(source["id"], original["company_source_id"])

        first = set_company_preference(
            self.store, "fixture", job["company_id"], "PREFERRED",
            "preferred-trigger-first", job_id=job["id"],
        )
        second = set_company_preference(
            self.store, "fixture", job["company_id"], "PREFERRED",
            "preferred-trigger-replay", job_id=job["id"],
        )
        self.assertEqual(first["discovery"]["request_id"], original["id"])
        self.assertEqual(second["discovery"]["request_id"], original["id"])

        with self.store.engine.connect() as connection:
            current = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == original["id"])).mappings().one())
            same_source_requests = connection.execute(select(m.company_discovery_requests.c.id).where(
                m.company_discovery_requests.c.company_id == job["company_id"],
                m.company_discovery_requests.c.company_source_id == source["id"],
                m.company_discovery_requests.c.profile_id == "fixture",
            )).scalars().all()
        self.assertEqual(current["trigger_job_id"], job["id"])
        self.assertEqual(current["profile_id"], "fixture")
        self.assertEqual(current["profile_version"], self.store.profile("fixture")["version"])
        self.assertEqual(current["candidate_id"], selected_candidate_id)
        self.assertEqual(current["company_source_id"], source["id"])
        self.assertIn("USER_PREFERRED_COMPANY", current["reasons"])
        self.assertEqual(current["source_snapshot"], {
            key: source[key] for key in (
                "company_id", "provider", "tenant", "endpoint", "collector_source_id",
            )
        })
        self.assertEqual(same_source_requests, [original["id"]])

        other_company_id = "policy-preference-other-company"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=other_company_id, name="Other Synthetic Employer", domain=""))
        wrong_company_request = "preferred-trigger-wrong-company"
        with self.assertRaisesRegex(ValueError, "Company preference job context is invalid"):
            set_company_preference(
                self.store, "fixture", other_company_id, "PREFERRED",
                wrong_company_request, job_id=job["id"],
            )
        with self.store.engine.connect() as connection:
            self.assertIsNone(connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == identity(
                    "company-preference", 1, "fixture", wrong_company_request,
                )
            )).scalar_one_or_none())
            retained = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == original["id"])).mappings().one())
        self.assertEqual(retained, current)

    def test_shared_ats_and_foreign_company_sources_do_not_suppress_priority_discovery(self):
        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            company_id = request["company_id"]
            selected_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == request["company_source_id"])).mappings().one())
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
        self.assertIn(urlsplit(selected_source["endpoint"]).hostname, {
            "boards-api.greenhouse.io", "boards.greenhouse.io", "job-boards.greenhouse.io",
        })
        from services.company_discovery.domains import record_company_domain
        record_company_domain(self.store, company_id, "employer.example",
            "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"])
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="policy-other-company", name="Other Synthetic Employer", domain=""))
            connection.execute(m.company_sources.insert().values(
                id="policy-other-company-direct-source", company_id="policy-other-company",
                provider="rss", tenant="foreign-origin", endpoint="https://employer.example/feed",
                career_url="https://employer.example/careers", discovered_automatically=True,
                collection_strategy="RSS", confidence=0.9, enabled=True,
                last_success="2026-11-24T12:00:00+00:00"))
            connection.execute(m.company_sources.insert().values(
                id="policy-subdomain-source", company_id=company_id,
                provider="rss", tenant="subdomain-origin",
                endpoint="https://jobs.employer.example/feed",
                career_url="https://jobs.employer.example/careers",
                discovered_automatically=True, collection_strategy="RSS", confidence=0.9,
                enabled=True, last_success="2026-11-24T12:00:00+00:00"))
            request_id = record_discovery_request(
                connection, job_id, self.store.profile("fixture"), is_new_company=False,
            )
            created = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one())
        self.assertIsNotNone(request_id)
        self.assertIn("HIGH_MATCH_JOB", created["reasons"])
        self.assertEqual(created["company_source_id"], selected_source["id"])

    def test_direct_source_needs_enabled_eligible_current_monitor_and_broad_profile(self):
        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            company_id = request["company_id"]
            aggregator_source_id = request["company_source_id"]
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
        direct_source, monitor = self.monitored_direct_source(company_id, "monitor-employer.example")

        # A source toggle uses source then monitor order and makes the monitor blocked.
        from services.company_discovery.sources import set_company_source_enabled
        set_company_source_enabled(self.store, direct_source["id"], enabled=False)
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)
        set_company_source_enabled(self.store, direct_source["id"], enabled=True)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == direct_source["id"]).values(last_success=None))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == direct_source["id"]).values(
                    last_success="2026-11-24T12:00:00+00:00"))

        # A legacy enabled/successful row without current monitoring authority is insufficient.
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == direct_source["id"]))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)
        from services.company_discovery.monitoring import configure_monitoring, source_version
        configure_monitoring(self.store, direct_source["id"], source_version(direct_source), 0, 3600)

        # A stale monitoring snapshot cannot authorize suppression.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == direct_source["id"]).values(
                    career_url="https://monitor-employer.example/careers/stale"))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == direct_source["id"]).values(
                    career_url="https://monitor-employer.example/careers"))

        # A non-eligible terminal monitor must not suppress fresh intake.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == direct_source["id"])
                .values(status="REDISCOVERY_REQUIRED"))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)

        # Disabled monitoring is not current authority, even if the source is enabled.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == direct_source["id"])
                .values(enabled=False, status="IDLE"))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)

        # Broad enabled-profile scope is required for recurring source coverage.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == direct_source["id"])
                .values(enabled=True, status="IDLE"))
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.profile_id == "fixture").values(enabled=False))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)

        # A changed source snapshot cannot rely on the old monitor authorization.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.profile_id == "fixture").values(enabled=True))
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == direct_source["id"]).values(
                    career_url="https://monitor-employer.example/careers/changed"))
        self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)

    def test_profile_narrowed_after_authority_scan_does_not_suppress_intake(self):
        from unittest.mock import patch
        from services.company_discovery.monitoring import _profiles

        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            company_id = request["company_id"]
            aggregator_source_id = request["company_source_id"]
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
        self.monitored_direct_source(company_id, "profile-race.example")

        def stale_profile_scan(connection):
            eligible = _profiles(connection)
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "all-source-monitoring").values(enabled=False))
            return eligible

        with patch("services.company_discovery.monitoring._profiles",
                   side_effect=stale_profile_scan):
            self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)
        self.assertEqual(self.store.count("company_discovery_requests"), 0)

    def test_invalid_monitor_authority_does_not_lock_search_profile(self):
        from unittest.mock import patch

        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            company_id = request["company_id"]
            aggregator_source_id = request["company_source_id"]
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
        direct_source, _ = self.monitored_direct_source(company_id, "invalid-monitor.example")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == direct_source["id"]).values(
                    career_url="https://invalid-monitor.example/careers/stale"))

        with patch("services.company_discovery.requests._lock_broad_search_profile_witness",
                   side_effect=AssertionError("Invalid monitor authority must not lock profiles")) as witness:
            self.assert_fresh_priority_request_admitted(job_id, aggregator_source_id)
        witness.assert_not_called()

    def test_fixture_intake_does_not_use_personal_monitor_suppression(self):
        from unittest.mock import patch

        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
        with patch("services.company_discovery.requests._fixture", return_value=True), \
             patch("services.company_discovery.requests._has_healthy_direct_source",
                   side_effect=AssertionError("FIXTURE intake must retain its native path")) as gate:
            with self.store.engine.begin() as connection:
                record_discovery_request(
                    connection, job_id, self.store.profile("fixture"), is_new_company=False,
                )
        gate.assert_not_called()

    def test_outbox_dispatches_high_priority_work_before_older_normal_work(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert(), [
                {"id": "normal-company", "kind": "COMPANY_DISCOVER", "entity_id": "normal",
                 "params": {"dispatch_priority": "NORMAL"}, "state": "QUEUED", "error": None,
                 "updated_at": "2026-10-09T10:00:00+00:00"},
                {"id": "high-company", "kind": "COMPANY_DISCOVER", "entity_id": "high",
                 "params": {"dispatch_priority": "HIGH"}, "state": "QUEUED", "error": None,
                 "updated_at": "2026-10-09T11:00:00+00:00"},
                {"id": "other-kind", "kind": "PREPARE", "entity_id": "profile",
                 "params": {}, "state": "QUEUED", "error": None,
                 "updated_at": "2026-10-09T09:00:00+00:00"},
            ])
            ids = [row["id"] for row in _pending_operations(connection)]
        self.assertEqual(ids, ["high-company", "other-kind", "normal-company"])

    def _queued_normal_request(self, *, verified=True):
        """Import a real fixture, then authorize discovery below its priority threshold."""
        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        self.profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            self.assertIsNone(request["operation_id"])
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_id == self.profile["id"],
                m.matches.c.profile_version == self.profile["version"],
            ).values(score=89))
            record_discovery_request(connection, request["trigger_job_id"], self.profile)
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        if verified:
            from services.company_discovery.domains import record_company_domain
            record_company_domain(self.store, request["company_id"], "employer.example",
                                  "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"])
        receipt = approve_discovery_request(
            self.store, request["id"], "https://employer.example/", request["revision"],
            confirm_company_identity=verified, confirmed_company_name=confirmed_company_name(self.store, request),
        )
        with self.store.engine.connect() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == receipt["operation_id"])).mappings().one())
        self.assertEqual(operation["params"]["dispatch_priority"], "NORMAL")
        return request, operation

    def _record_score(self, connection, request, score=90):
        connection.execute(update(m.matches).where(
            m.matches.c.job_id == request["trigger_job_id"],
            m.matches.c.profile_id == self.profile["id"],
            m.matches.c.profile_version == self.profile["version"],
        ).values(score=score))
        return record_discovery_request(connection, request["trigger_job_id"], self.profile)

    def test_queued_discovery_is_promoted_once_without_replacing_authority_or_retry_state(self):
        request, operation = self._queued_normal_request()
        # Existing retry information is scheduling authority, not reset by a rescore.
        retry_state = {"attempt_count": 2, "retry_count": 1,
                           "next_attempt_at": "2026-01-01T10:00:00+00:00",
                           "recovery_metadata": {"synthetic": "retained"}}
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation["id"])
                               .values(**retry_state))
            connection.execute(m.operations.insert().values(
                id="older-normal", kind="COMPANY_DISCOVER", entity_id="other-company",
                params={"dispatch_priority": "NORMAL"}, state="QUEUED",
                updated_at="2026-01-01T09:00:00+00:00"))
            self._record_score(connection, request, 89)
            unchanged = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
            self.assertEqual(unchanged, {**operation, **retry_state})
            self.assertEqual(self._record_score(connection, request), request["id"])
            # Repeated collection/rescoring cannot enqueue duplicate work or audit records.
            self._record_score(connection, request, 95)
        with self.store.engine.connect() as connection:
            actual = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
            current = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            ids = [row["id"] for row in _pending_operations(connection)]
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == request["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PRIORITY_PROMOTED")).scalars().all()
        self.assertEqual(actual, {**operation, **retry_state,
                                  "params": {**operation["params"], "dispatch_priority": "HIGH"}})
        self.assertEqual(current["operation_id"], operation["id"])
        self.assertEqual(current["revision"], request["revision"])
        self.assertEqual(current["highest_match_score"], 95)
        self.assertIn("HIGH_MATCH_JOB", current["reasons"])
        self.assertEqual(ids, [operation["id"], "older-normal"])
        self.assertEqual(audits, [{"revision": request["revision"],
                                 "operation_id": operation["id"],
                                 "previous_priority": "NORMAL", "dispatch_priority": "HIGH"}])
        self.assertEqual(self.store.count("worker_operations"), 2)
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_unverified_review_candidate_keeps_its_distinct_identity_when_promoted(self):
        request, operation = self._queued_normal_request(verified=False)
        self.assertEqual(request["authorization"], "USER_CANDIDATE")
        self.assertNotEqual(operation["entity_id"], request["company_id"])
        with self.store.engine.begin() as connection:
            self._record_score(connection, request)
        with self.store.engine.connect() as connection:
            actual = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
        self.assertEqual(actual, {**operation, "params": {
            **operation["params"], "dispatch_priority": "HIGH"}})
        self.assertEqual(self.store.count("company_domains"), 0)

    def test_old_normal_delivery_defers_to_promoted_work_without_consuming_attempt(self):
        request, operation = self._queued_normal_request()
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id="old-normal-delivery", kind="COMPANY_DISCOVER", entity_id="other-company",
                params={"dispatch_priority": "NORMAL"}, state="QUEUED",
                updated_at="2026-01-01T09:00:00+00:00"))
            before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == "old-normal-delivery")).mappings().one())
            self._record_score(connection, request)
        # RQ may already contain the normal operation before the promoted task.
        self.assertIsNone(claim(self.store, "old-normal-delivery"))
        with self.store.engine.connect() as connection:
            self.assertEqual(dict(connection.execute(select(m.operations).where(
                m.operations.c.id == "old-normal-delivery")).mappings().one()), before)
            self.assertFalse(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == "old-normal-delivery")).first())
        claimed = claim(self.store, operation["id"])
        self.assertEqual(claimed["params"]["dispatch_priority"], "HIGH")
        self.assertEqual(claimed["attempt_count"], 1)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation["id"])
                               .values(state="COMPLETED"))
        self.assertEqual(claim(self.store, "old-normal-delivery")["attempt_count"], 1)

    def test_cancelled_backoff_terminal_or_other_category_high_work_does_not_block_claim(self):
        cases = [{"cancel_requested": True}, {"next_attempt_at": "2099-01-01T00:00:00+00:00"},
                 {"state": "COMPLETED"}, {"kind": "PREPARE"}]
        for index, values in enumerate(cases):
            with self.subTest(values=values):
                normal_id, high_id = f"normal-{index}", f"high-{index}"
                with self.store.engine.begin() as connection:
                    connection.execute(m.operations.insert().values(
                        id=normal_id, kind="COMPANY_DISCOVER", entity_id="other-company",
                        params={"dispatch_priority": "NORMAL"}, state="QUEUED",
                        updated_at="2026-01-01T09:00:00+00:00"))
                    connection.execute(m.operations.insert().values(**{
                        "id": high_id, "kind": "COMPANY_DISCOVER", "entity_id": "high-company",
                        "params": {"dispatch_priority": "HIGH"}, "state": "QUEUED",
                        "updated_at": "2026-01-01T09:00:00+00:00", **values}))
                    high_before = dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == high_id)).mappings().one())
                self.assertEqual(claim(self.store, normal_id)["attempt_count"], 1)
                with self.store.engine.begin() as connection:
                    self.assertEqual(dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == high_id)).mappings().one()), high_before)
                    connection.execute(update(m.operations).where(m.operations.c.id == normal_id)
                                       .values(state="COMPLETED"))

    def test_promoted_retry_keeps_future_deadline_and_revoked_source_still_blocks_authorization(self):
        request, operation = self._queued_normal_request()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == operation["id"])
                               .values(next_attempt_at="2099-01-01T00:00:00+00:00", retry_count=1))
            self._record_score(connection, request)
        self.assertIsNone(claim(self.store, operation["id"]))
        from services.company_discovery.public_client import PublicFetchError
        from services.company_discovery.requests import authorize_discovery_request
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == self.source)
                               .values(enabled=False))
            promoted = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
        self.assertEqual(promoted["params"]["dispatch_priority"], "HIGH")
        self.assertEqual(promoted["next_attempt_at"], "2099-01-01T00:00:00+00:00")
        self.assertEqual(promoted["retry_count"], 1)
        self.assertEqual(promoted["attempt_count"], 0)
        with self.assertRaisesRegex(PublicFetchError, "SOURCE_DISABLED"):
            authorize_discovery_request(self.store, promoted)

    def test_promotion_rolls_back_with_match_and_request_transaction(self):
        request, operation = self._queued_normal_request()
        with (self.assertRaisesRegex(RuntimeError, "synthetic rollback"),
              self.store.engine.begin() as connection):
            self._record_score(connection, request)
            raise RuntimeError("synthetic rollback")
        with self.store.engine.connect() as connection:
            self.assertEqual(dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one()), operation)
            self.assertEqual(dict(connection.execute(select(m.company_discovery_requests))
                                  .mappings().one()), request)
            self.assertEqual(connection.execute(select(m.matches.c.score).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_version == self.profile["version"],
            )).scalar_one(), 89)
            self.assertFalse(connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PRIORITY_PROMOTED")).first())

    def test_rescore_does_not_promote_claimed_terminal_cancelled_or_foreign_work(self):
        request, operation = self._queued_normal_request()
        params = operation["params"]
        cases = [{"state": state} for state in
                 ("RUNNING", "COMPLETED", "FAILED", "BLOCKED", "CANCELLED")]
        cases += [{"cancel_requested": True}, {"kind": "DISCOVER"}, {"entity_id": "other"},
                  {"params": {**params, "discovery_request_id": "other"}},
                  {"params": {**params, "discovery_request_revision": request["revision"] + 1}},
                  {"params": {**params, "profile_id": "other"}},
                  {"params": {**params, "profile_version": self.profile["version"] + "-stale"}},
                  {"params": {**params, "candidate": {**params["candidate"],
                                                      "company_website": "https://other.example/"}}},
                  {"params": {**params, "candidate": None}}, {"params": None}]
        # JSON null is a persisted malformed payload; it is not new discovery authority.
        for values in cases:
            with self.subTest(values=values), self.store.engine.begin() as connection:
                before = {**operation, **values}
                connection.execute(update(m.operations).where(m.operations.c.id == operation["id"])
                                   .values(**before))
                self._record_score(connection, request)
                actual = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation["id"])).mappings().one())
                self.assertEqual(actual, before)
        self.assertEqual(self.store.count("worker_operations"), 1)
        with self.store.engine.connect() as connection:
            self.assertFalse(connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PRIORITY_PROMOTED")).first())


@unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"), "disposable PostgreSQL not configured")
class CompanyDiscoveryPolicyPostgresTests(CompanyDiscoveryPolicyTests):
    """Exercise identical policy and promotion transactions in an isolated PG schema."""

    from tests.integration.test_lever_form_review_flow import (
        LeverFormReviewPostgresFlowTests as _Fixture,
    )
    _new_store = _Fixture._new_store
    _drop_schema = _Fixture._drop_schema

    def test_locked_search_profile_does_not_suppress_priority_intake(self):
        self.save_profile(minimum_match_for_discovery=70, priority_match_for_discovery=90)
        self.collect()
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            job_id = request["trigger_job_id"]
            company_id = request["company_id"]
            aggregator_source_id = request["company_source_id"]
            connection.execute(delete(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request["id"]))
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
        self.monitored_direct_source(company_id, "profile-lock.example")

        # Hold an uncommitted profile narrowing on a separate connection. The
        # intake scan sees the prior broad row, but its authority lock must
        # skip this busy row and admit the automatic request without waiting.
        blocker = self.store.engine.connect()
        blocker_transaction = blocker.begin()
        try:
            blocker.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "all-source-monitoring").values(enabled=False))
            with self.store.engine.begin() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '1500ms'")
                request_id = record_discovery_request(
                    connection, job_id, self.store.profile("fixture"), is_new_company=False,
                )
                self.assertIsNotNone(request_id)
                created = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id)).mappings().one())
                self.assertIn("HIGH_MATCH_JOB", created["reasons"])
                self.assertEqual(created["company_source_id"], aggregator_source_id)
            blocker_transaction.commit()
        finally:
            if blocker_transaction.is_active:
                blocker_transaction.rollback()
            blocker.close()
        with self.store.engine.connect() as connection:
            self.assertFalse(connection.execute(select(m.search_profiles.c.id).where(
                m.search_profiles.c.id == "all-source-monitoring",
                m.search_profiles.c.enabled.is_(True))).first())

    def test_profile_update_after_validation_waits_for_renewal_commit(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        active = self.save_profile(priority_match_for_discovery=97)
        checked, release, writer_entered, writer_finished = (threading.Event() for _ in range(4))
        local = threading.local()
        backend = {}

        def before_execute(connection, cursor, statement, parameters, context, executemany):
            if (getattr(local, "role", None) == "writer"
                    and statement.startswith(f"UPDATE {m.profiles.name}") and not writer_entered.is_set()):
                backend["writer"] = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                writer_entered.set()

        def after_execute(connection, cursor, statement, parameters, context, executemany):
            if getattr(local, "role", None) != "renewal":
                return
            if "FROM company_discovery_requests" in statement and "FOR UPDATE" in statement:
                local.request_locked = True
            if (getattr(local, "request_locked", False) and f"SELECT {m.profiles.name}.version" in statement
                    and not checked.is_set()):
                checked.set()
                if not release.wait(5):
                    raise AssertionError("Synthetic renewal validation was not released")

        def renew():
            local.role = "renewal"
            with self.store.engine.begin() as connection:
                backend["renewal"] = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                return record_discovery_request(connection, original["trigger_job_id"], active,
                                                explicit_reason="USER_PREFERRED_COMPANY")

        def update_profile():
            local.role = "writer"
            try:
                return self.save_profile(priority_match_for_discovery=98)
            finally:
                writer_finished.set()

        event.listen(self.store.engine, "before_cursor_execute", before_execute)
        event.listen(self.store.engine, "after_cursor_execute", after_execute)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                renewal = pool.submit(renew)
                try:
                    self.assertTrue(checked.wait(5), "Renewal did not reach its post-request version check")
                    writer = pool.submit(update_profile)
                    self.assertTrue(writer_entered.wait(5), "Profile writer did not attempt its row update")
                    blockers = []
                    deadline = time.monotonic() + 5
                    with self.store.engine.connect() as observer:
                        while time.monotonic() < deadline and not writer_finished.is_set():
                            blockers = observer.execute(text("SELECT pg_blocking_pids(:pid)"),
                                                        {"pid": backend["writer"]}).scalar_one()
                            if backend["renewal"] in blockers:
                                break
                            time.sleep(.01)
                    self.assertIn(backend["renewal"], blockers,
                                  "Profile update escaped the validated renewal transaction")
                    self.assertFalse(writer_finished.is_set())
                finally:
                    release.set()
                self.assertEqual(renewal.result(timeout=5), original["id"])
                latest = writer.result(timeout=5)
        finally:
            release.set()
            event.remove(self.store.engine, "before_cursor_execute", before_execute)
            event.remove(self.store.engine, "after_cursor_execute", after_execute)

        with self.store.engine.connect() as connection:
            renewed = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == original["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED",
            )).scalars().all()
        self.assertEqual(renewed["profile_version"], active["version"])
        self.assertEqual(renewed["revision"], original["revision"] + 1)
        self.assertEqual(len(audits), 1)
        self.assertEqual(self.store.profile("fixture")["version"], latest["version"])
        self.assertNotEqual(latest["version"], active["version"])

    def test_profile_writer_lock_rejects_renewal_without_partial_rebinding(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        active = self.save_profile(priority_match_for_discovery=97)

        def renew():
            with self.store.engine.begin() as connection:
                return record_discovery_request(connection, original["trigger_job_id"], active,
                                                explicit_reason="USER_PREFERRED_COMPANY")

        # The same non-key UPDATE used by save_profile's compare-and-lock.
        with self.store.engine.begin() as writer:
            writer.execute(update(m.profiles).where(m.profiles.c.id == active["id"]).values(
                version=active["version"]))
            with ThreadPoolExecutor(max_workers=1) as pool:
                contender = pool.submit(renew)
                with self.assertRaisesRegex(ValueError, "^DISCOVERY_PROFILE_CHANGED$"):
                    contender.result(timeout=6)
        with self.store.engine.connect() as connection:
            retained = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            audits = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == original["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED",
            )).scalars().all()
        self.assertEqual(retained, original)
        self.assertEqual(audits, [])
        self.assertEqual(renew(), original["id"])

    def test_locked_job_defers_profile_renewal_without_losing_original_intent(self):
        self.collect()
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        active_profile = self.save_profile(priority_match_for_discovery=97)
        locked = threading.Event()
        release = threading.Event()

        def hold_job_update_lock():
            with self.store.engine.begin() as connection:
                connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.id == original["trigger_job_id"]).with_for_update()).scalar_one()
                locked.set()
                if not release.wait(5):
                    raise AssertionError("Synthetic job lock was not released")

        with ThreadPoolExecutor(max_workers=1) as pool:
            owner = pool.submit(hold_job_update_lock)
            try:
                self.assertTrue(locked.wait(5), "Owner did not lock the job")
                with self.store.engine.begin() as connection:
                    result = record_discovery_request(
                        connection, original["trigger_job_id"], active_profile,
                        explicit_reason="USER_PREFERRED_COMPANY",
                    )
                self.assertEqual(result, original["id"])
                with self.store.engine.connect() as connection:
                    waiting = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
                self.assertEqual(waiting, original)
            finally:
                release.set()
            owner.result(timeout=5)

        with self.store.engine.begin() as connection:
            record_discovery_request(connection, original["trigger_job_id"], active_profile,
                                     explicit_reason="USER_PREFERRED_COMPANY")
        with self.store.engine.connect() as connection:
            renewed = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            audit_count = len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == original["id"],
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_PROFILE_RENEWED",
            )).scalars().all())
        self.assertEqual(renewed["profile_version"], active_profile["version"])
        self.assertEqual(renewed["revision"], original["revision"] + 1)
        self.assertEqual(audit_count, 1)

    def test_promotion_and_worker_claim_serialize_without_replacing_the_claim(self):
        self._assert_promotion_claim_order("promote")

    def test_worker_claim_wins_without_later_rescore_rewriting_running_params(self):
        self._assert_promotion_claim_order("claim")

    def _assert_promotion_claim_order(self, first):
        request, operation = self._queued_normal_request()
        owner_locked = threading.Event()
        contender_started = threading.Event()
        release_owner = threading.Event()
        local = threading.local()

        def is_operation_lock(statement):
            return "FROM worker_operations" in statement and "FOR UPDATE" in statement

        def before_execute(connection, cursor, statement, parameters, context, executemany):
            if getattr(local, "role", None) != first and is_operation_lock(statement):
                contender_started.set()

        def after_execute(connection, cursor, statement, parameters, context, executemany):
            if getattr(local, "role", None) == first and is_operation_lock(statement):
                owner_locked.set()
                if not release_owner.wait(5):
                    raise AssertionError("Synthetic operation-lock owner was not released")

        def run(role):
            local.role = role
            if role == "claim":
                return claim(self.store, operation["id"])
            with self.store.engine.begin() as connection:
                return self._record_score(connection, request)

        event.listen(self.store.engine, "before_cursor_execute", before_execute)
        event.listen(self.store.engine, "after_cursor_execute", after_execute)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                owner = pool.submit(run, first)
                try:
                    self.assertTrue(owner_locked.wait(5), "Owner did not lock the operation")
                    second = "claim" if first == "promote" else "promote"
                    contender = pool.submit(run, second)
                    self.assertTrue(contender_started.wait(5), "Contender did not attempt its lock")
                    self.assertFalse(contender.done())
                finally:
                    release_owner.set()
                owner_result = owner.result(timeout=5)
                contender_result = contender.result(timeout=5)
                claimed = owner_result if first == "claim" else contender_result
        finally:
            release_owner.set()
            event.remove(self.store.engine, "before_cursor_execute", before_execute)
            event.remove(self.store.engine, "after_cursor_execute", after_execute)
        self.assertEqual(claimed["id"], operation["id"])
        self.assertEqual(claimed["state"], "RUNNING")
        self.assertEqual(claimed["attempt_count"], 1)
        self.assertEqual(claimed["params"]["dispatch_priority"],
                         "HIGH" if first == "promote" else "NORMAL")
        with self.store.engine.connect() as connection:
            persisted = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
            current = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        self.assertEqual(persisted, claimed)
        self.assertEqual(current["operation_id"], operation["id"])
        self.assertIn("HIGH_MATCH_JOB", current["reasons"])


if __name__ == "__main__":
    unittest.main()
