"""Integration proof for #148 (MJ-REQ-147): deduplication, double-click, and restart safety.

NOTE: Proven strictly against local synthetic fixtures and SQLite only.
No claim is made about real ATS vendors or live external employer submissions.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import ipaddress
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.applications.submission_admission import _duplicate_submission_exists
from services.dedupe.ingestion_identity import canonical_ingestion_decision
from services.dedupe.policy import duplicate_confidence
from services.dedupe.signals import canonical_application_url
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


@contextmanager
def block_outside_network():
    """Fail immediately if Python attempts any non-loopback socket connect."""
    blocked: list[object] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host = address[0]
            if not _is_loopback_host(host):
                blocked.append(address)
                raise AssertionError(f"Outside network access blocked: {address!r}")
        return real_connect(sock, address)

    def guarded_create_connection(address, *args, **kwargs):
        if isinstance(address, tuple) and address:
            host = address[0]
            if not _is_loopback_host(host):
                blocked.append(address)
                raise AssertionError(f"Outside network access blocked: {address!r}")
        return real_create_connection(address, *args, **kwargs)

    with (
        patch.object(socket.socket, "connect", guarded_connect),
        patch.object(socket, "create_connection", guarded_create_connection),
    ):
        yield blocked


class SubmitOnceAllSources148IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-submit-once-148-int-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = "http://127.0.0.1:1"
        self.db_url = f"sqlite:///{(self.root / 'submit-once-148.db').as_posix()}"
        self.store = Store(self.db_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.company_id = "company-submit-once-148"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id,
                "name": "Synthetic Submit Once Employer",
                "domain": "submit-once.example.invalid",
            })
            upsert(connection, m.company_ats_tenants, {
                "id": "tenant-submit-once-148",
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant_identifier": "acmetwo",
                "organization_identifier": "acmetwo",
                "board_identifier": "acmetwo",
                "confidence": 0.96,
                "evidence": ["PUBLIC_API_BOARD"],
                "first_seen_at": "2026-12-01T00:00:00Z",
                "last_seen_at": "2026-12-01T00:00:00Z",
            })
        self.env = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.db_url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_outside_network_guard_blocks_non_loopback_address(self):
        with block_outside_network() as blocked:
            with self.assertRaisesRegex(AssertionError, "Outside network access blocked"):
                socket.create_connection(("203.0.113.10", 443), timeout=1)
        self.assertEqual(blocked, [("203.0.113.10", 443)])

    def test_duplicate_submission_blocked_across_verified_ats_opaque_requisition_aliases(self):
        job_a = identity("submit-once-148", "job-a")
        job_b = identity("submit-once-148", "job-b")
        job_similar = identity("submit-once-148", "job-similar")
        other_company = "company-other-148"
        job_other_company = identity("submit-once-148", "job-other-company")
        profile_version = self.store.profile("fixture")["version"]

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": other_company,
                "name": "Unrelated Other Employer",
                "domain": "other-employer.example.invalid",
            })
            for job_id, company_id, req, title in (
                (job_a, self.company_id, "dice-opaque-123", "Platform Engineer"),
                (job_b, self.company_id, "hiring-opaque-123", "Platform Engineer"),
                (job_similar, self.company_id, "opaque-124", "Platform Engineer II"),
                (job_other_company, other_company, "other-opaque-123", "Platform Engineer"),
            ):
                upsert(connection, m.jobs, {
                    "id": job_id,
                    "company_id": company_id,
                    "requisition": req,
                    "title": title,
                    "description": f"Synthetic posting {req}.",
                    "skills": ["Python"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                    "attributes": {},
                })
            for route_id, job_id, company_id, req, url in (
                ("route-a", job_a, self.company_id, "dice-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice&trk=d1"),
                ("route-b", job_b, self.company_id, "hiring-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiringcafe&fbclid=fb1"),
                ("route-similar", job_similar, self.company_id, "opaque-124",
                 "https://boards.greenhouse.io/acmetwo/jobs/124?utm_source=dice"),
                ("route-other-company", job_other_company, other_company, "other-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?gh_src=other"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_id,
                    "company_id": company_id,
                    "provider": "greenhouse",
                    "tenant": "acmetwo",
                    "requisition": req,
                    "url": url,
                })

            app_b_id = identity(job_b, "fixture")
            app_similar_id = identity(job_similar, "fixture")
            app_other_id = identity(job_other_company, "fixture")
            for app_id, job_id, route_id, state in (
                (app_b_id, job_b, "route-b", "READY_TO_SUBMIT"),
                (app_similar_id, job_similar, "route-similar", "READY_TO_SUBMIT"),
                (app_other_id, job_other_company, "route-other-company", "READY_TO_SUBMIT"),
            ):
                upsert(connection, m.applications, {
                    "id": app_id,
                    "job_id": job_id,
                    "route_id": route_id,
                    "profile_id": "fixture",
                    "profile_version": profile_version,
                    "state": state,
                    "target": "MOCK",
                    "fact_ids": [],
                    "trace": [],
                    "document_version": 1,
                    "confirmation": None,
                    "created_at": "2026-12-25T12:00:00+00:00",
                    "submitted_at": None,
                })

            for prior_state in ("SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED"):
                with self.subTest(prior_state=prior_state):
                    upsert(connection, m.applications, {
                        "id": identity(job_a, "fixture"),
                        "job_id": job_a,
                        "route_id": "route-a",
                        "profile_id": "fixture",
                        "profile_version": profile_version,
                        "state": prior_state,
                        "target": "MOCK",
                        "fact_ids": [],
                        "trace": [],
                        "document_version": 1,
                        "confirmation": None,
                        "created_at": "2026-12-25T11:00:00+00:00",
                        "submitted_at": "2026-12-25T11:01:00+00:00",
                    }, replace=True)
                    app_b = dict(connection.execute(select(m.applications).where(
                        m.applications.c.id == app_b_id)).mappings().one())
                    job_b_row = dict(connection.execute(select(m.jobs).where(
                        m.jobs.c.id == job_b)).mappings().one())
                    self.assertTrue(_duplicate_submission_exists(connection, app_b, job_b_row))

                    app_sim = dict(connection.execute(select(m.applications).where(
                        m.applications.c.id == app_similar_id)).mappings().one())
                    job_sim_row = dict(connection.execute(select(m.jobs).where(
                        m.jobs.c.id == job_similar)).mappings().one())
                    self.assertFalse(_duplicate_submission_exists(connection, app_sim, job_sim_row))

                    app_other = dict(connection.execute(select(m.applications).where(
                        m.applications.c.id == app_other_id)).mappings().one())
                    job_other_row = dict(connection.execute(select(m.jobs).where(
                        m.jobs.c.id == job_other_company)).mappings().one())
                    self.assertFalse(_duplicate_submission_exists(connection, app_other, job_other_row))

    def test_tracking_url_aliases_attach_same_job_while_similar_titles_stay_separate(self):
        job_target = identity("submit-once-148", "platform-123")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_target,
                "company_id": self.company_id,
                "requisition": "123",
                "title": "Platform Engineer",
                "description": "Build distributed Python APIs and Kubernetes services.",
                "skills": ["Python", "Kubernetes"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-canonical-123",
                "job_id": job_target,
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant": "acmetwo",
                "requisition": "123",
                "url": "https://boards.greenhouse.io/acmetwo/jobs/123",
            })

            board_urls = [
                ("dice", "dice-1",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice&trk=d1"),
                ("hiringcafe", "hc-2",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiringcafe&fbclid=fb1"),
                ("remoterocket", "rr-3",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?lever-source=rr&ref=3&gclid=g1"),
            ]
            for source, source_job_id, app_url in board_urls:
                self.assertEqual(
                    canonical_application_url(app_url),
                    "https://boards.greenhouse.io/acmetwo/jobs/123",
                )
                decision = canonical_ingestion_decision(
                    connection,
                    company_id=self.company_id,
                    proposed_id=identity("submit-once-148", source, source_job_id),
                    posting_id=identity("submit-once-148", "posting", source, source_job_id),
                    application_url=app_url,
                    provider=source,
                    tenant=source,
                    requisition=source_job_id,
                    batch_identities={},
                )
                self.assertEqual(decision.reason, "UNIQUE_SPECIFIC_APPLICATION_ROUTE")
                self.assertEqual(decision.job["id"], job_target)

            # Different posting at the same employer with a very similar title must NOT merge.
            distinct_decision = canonical_ingestion_decision(
                connection,
                company_id=self.company_id,
                proposed_id=identity("submit-once-148", "platform-124"),
                posting_id=identity("submit-once-148", "posting", "platform-124"),
                application_url="https://boards.greenhouse.io/acmetwo/jobs/124?utm_source=dice",
                provider="greenhouse",
                tenant="acmetwo",
                requisition="124",
                batch_identities={},
            )
            self.assertEqual(distinct_decision.reason, "NO_SAFE_TARGET")
            self.assertIsNone(distinct_decision.job)

        left = {
            "title": "Platform Engineer",
            "description": "Build distributed Python APIs and Kubernetes services for core platform.",
            "company": {"name": "Acme", "domains": ["submit-once.example.invalid"]},
            "ats_tenant": "acmetwo",
            "requisition": "123",
            "application_url": "https://boards.greenhouse.io/acmetwo/jobs/123?gh_src=dice",
        }
        right = {
            "title": "Platform Engineer II",
            "description": "Design mobile telemetry pipelines and iOS crash reporting dashboards.",
            "company": {"name": "Acme", "domains": ["submit-once.example.invalid"]},
            "ats_tenant": "acmetwo",
            "requisition": "124",
            "application_url": "https://boards.greenhouse.io/acmetwo/jobs/124?gh_src=dice",
        }
        confidence = duplicate_confidence(left, right)
        self.assertEqual(confidence["disposition"], "SEPARATE")

    def test_all_sources_prepare_double_click_and_restart_keep_one_application(self):
        job_id = identity("submit-once-148", "four-boards")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": "123",
                "title": "Platform Engineer",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            for route_id, req, url in (
                ("route-dice", "dice-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice&trk=d1"),
                ("route-hiring", "hiring-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiringcafe&fbclid=fb1"),
                ("route-remote", "remote-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?lever-source=rr&ref=rr1&gclid=g1"),
                ("route-company", "company-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_id,
                    "company_id": self.company_id,
                    "provider": "greenhouse",
                    "tenant": "acmetwo",
                    "requisition": req,
                    "url": url,
                })
            for posting_id, source, source_job_id, url in (
                ("listing-dice", "dice", "dice-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice"),
                ("listing-hiring", "hiringcafe", "hiring-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiringcafe"),
                ("listing-remote", "remoterocket", "remote-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?ref=remoterocket"),
                ("listing-company", "company-page", "company-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123"),
            ):
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": job_id,
                    "source": source,
                    "source_job_id": source_job_id,
                    "source_url": f"https://{source}.example.invalid/{source_job_id}",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-25T12:00:00Z",
                })

        profile_version = self.store.profile("fixture")["version"]
        with block_outside_network() as blocked:
            with TestClient(create_app(
                self.store, self.origin, self.root, operation_mode="FIXTURE",
            )) as client:
                payload = {
                    "profile_id": "fixture",
                    "job_id": job_id,
                    "request_id": "all-sources-double-click-148",
                    "expected_profile_version": profile_version,
                    "route_mode": "ALL_DISTINCT",
                }
                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = list(pool.map(
                        lambda _: client.post("/applications", json=payload),
                        range(2),
                    ))
                for response in responses:
                    self.assertEqual(response.status_code, 202, response.text)
                first, second = (r.json() for r in responses)
                self.assertEqual(first["operation_id"], second["operation_id"])
                self.assertEqual(first["application_id"], second["application_id"])
                self.assertEqual(len(first["route_ids"]), 1)
                with patch(
                    "workers.tasks.apply_mock",
                    side_effect=AssertionError("Preparation must not submit externally"),
                ):
                    result = execute_operation(first["operation_id"])
                self.assertEqual(result["status"], "COMPLETED", result)

            # Simulate application restart by disposing and reopening the Store.
            self.store.engine.dispose()
            reopened = Store(self.db_url)
            try:
                with TestClient(create_app(
                    reopened, self.origin, self.root, operation_mode="FIXTURE",
                )) as client:
                    settings = client.get("/settings")
                    self.assertEqual(settings.status_code, 200, settings.text)
                    self.assertIs(settings.json()["external_submission_enabled"], False)
                    replay = client.post("/applications", json={
                        "profile_id": "fixture",
                        "job_id": job_id,
                        "request_id": "all-sources-after-restart-148",
                        "expected_profile_version": profile_version,
                        "route_mode": "ALL_DISTINCT",
                    })
                    self.assertEqual(replay.status_code, 202, replay.text)
                    self.assertEqual(replay.json()["application_id"], first["application_id"])
                    self.assertEqual(replay.json()["application_channel_mode"], "SAME_CHANNEL")
                with reopened.engine.connect() as connection:
                    apps = connection.execute(select(m.applications)).mappings().all()
                    choices = connection.execute(select(m.application_route_choices)).mappings().all()
                self.assertEqual(len(apps), 1)
                self.assertEqual(len(choices), 1)
            finally:
                reopened.engine.dispose()
        self.assertEqual(blocked, [])


if __name__ == "__main__":
    unittest.main()
