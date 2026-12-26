"""Explicitly saved redirect destinations become durable, selectable routes."""
import copy
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE


class ReviewedEmployerRouteSaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-reviewed-route-save-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'routes.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile = copy.deepcopy(PROFILE)
        self.store.save_profile(self.profile)
        self.profile_version = self.store.profile(self.profile["id"])["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "route-save-company", "name": "Route Save Employer",
                "domain": "routesave.example",
            })
            upsert(connection, m.jobs, {
                "id": "route-save-job", "company_id": "route-save-company",
                "requisition": "req-7", "title": "Systems Engineer",
                "description": "Support systems.", "skills": [], "location": "Remote",
                "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-save-aggregator", "job_id": "route-save-job",
                "company_id": "route-save-company", "provider": "job-board",
                "tenant": "", "requisition": "req-7",
                "url": "https://board.example/jobs/req-7",
            })
            upsert(connection, m.company_ats_tenants, {
                "id": "route-save-tenant", "company_id": "route-save-company",
                "provider": "greenhouse", "tenant_identifier": "routesave",
                "organization_identifier": "", "board_identifier": "",
                "confidence": 0.95, "evidence": ["PUBLIC_API_BOARD"],
                "first_seen_at": "2026-10-09T00:00:00Z",
                "last_seen_at": "2026-10-09T00:00:00Z",
            })
            upsert(connection, m.matches, {
                "id": "route-save-match",
                "job_id": "route-save-job", "profile_id": self.profile["id"],
                "profile_version": self.profile_version, "score": 91,
                "missing": [], "components": {},
            })
            upsert(connection, m.company_domains, {
                "id": "route-save-domain",
                "company_id": "route-save-company", "domain": "routesave.example",
                "confidence": 0.99, "verified": True,
                "verification_method": "VERIFIED_EXISTING_DOMAIN",
                "first_seen_at": "2026-10-09T00:00:00Z",
                "last_verified_at": "2026-10-09T00:00:00Z",
                "evidence": ["SYNTHETIC_VERIFIED_EMPLOYER_DOMAIN"],
            })
        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def client(self):
        return TestClient(self.app)

    def route_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.routes)).scalar_one()

    def operation_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.operations)).scalar_one()

    def verified_ats_result(self):
        return {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://boards.greenhouse.io/routesave/jobs/77",
            "provider": "greenhouse", "tenant": "routesave",
        }

    def create_approved_route_intent_operation(self, request_id):
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": request_id},
                )
                self.assertEqual(saved.status_code, 201, saved.text)
                approved = client.post(
                    f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                    f"{request_id}/approve",
                    json={"expected_profile_version": self.profile_version, "revision": 1},
                )
                self.assertEqual(approved.status_code, 200, approved.text)
                self.assertEqual(approved.json()["state"], "QUEUED")
                return approved.json()["operation_id"], saved.json()["verified_route_discovery_intent"]

    def execute_typed_operation_with_fictional_board(self, request_id, board_tenant, *, public_feed=False):
        from types import SimpleNamespace
        import httpx
        import json
        import rq
        import socket
        import subprocess
        from services.discovery.sources.greenhouse import Greenhouse
        from workers.tasks import execute_operation

        operation_id, intent = self.create_approved_route_intent_operation(request_id)
        home = '<html><title>Route Save Employer</title><a href="/careers">Careers</a></html>'
        feed = ('<link rel="alternate" type="application/json" title="Jobs feed" '
                'href="/jobs.json">' if public_feed else '')
        board_link = (f'<a href="https://boards.greenhouse.io/{board_tenant}/jobs/77">'
                      'Open roles</a>' if board_tenant else '')
        careers = ('<html><title>Route Save Employer Careers</title><h1>Route Save Employer</h1>'
                   f'{feed}{board_link}</html>')
        pages = {
            "https://routesave.example": home,
            "https://routesave.example/careers": careers,
        }
        response_calls = []

        def bounded_page(_client, url, *_args, **_kwargs):
            response_calls.append(url)
            if str(url) == "https://routesave.example/jobs.json":
                body = json.dumps({
                    "version": "https://jsonfeed.org/version/1",
                    "items": [{
                        "id": "synthetic-wrong-board-job",
                        "title": "Synthetic unapproved board job",
                        "url": "https://boards.greenhouse.io/unapproved/jobs/9",
                        "content_text": "Synthetic public feed fixture.",
                    }],
                })
                return SimpleNamespace(
                    url=str(url), text=body, content=body.encode("utf-8"), history=(),
                    status_code=200, headers={"content-type": "application/json"},
                )
            html = pages.get(str(url))
            if html is None:
                raise AssertionError(f"unexpected fictional employer request: {url}")
            return SimpleNamespace(
                url=str(url), text=html, content=html.encode("utf-8"),
                history=(), status_code=200, headers={"content-type": "text/html"},
            )

        raw_job = {
            "id": 7701, "internal_job_id": 771,
            "title": "Synthetic Systems Engineer", "location": {"name": "Remote"},
            "content": "Build and support synthetic systems with Python and SQL.",
            "updated_at": "2026-12-16T00:00:00Z",
            "absolute_url": f"https://job-boards.greenhouse.io/{board_tenant}/jobs/7701",
        }
        ats_calls = []

        def fake_ats_transport(request):
            ats_calls.append(str(request.url))
            if request.url.host != "boards-api.greenhouse.io":
                raise AssertionError(f"unexpected fictional ATS host: {request.url.host}")
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [raw_job], "meta": {"total": 1}})
            return httpx.Response(200, json={"name": "Route Save Employer"})

        class FakeClient:
            def close(self):
                return None

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient", return_value=FakeClient()) as client, \
             patch("services.company_discovery.flywheel.internal_career_links",
                   return_value=["https://routesave.example/careers"]), \
             patch("services.company_discovery.flywheel.bounded_get", side_effect=bounded_page), \
             patch("services.discovery.sources.http_client.SourceTransport",
                   side_effect=lambda _check: httpx.MockTransport(fake_ats_transport)), \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        client.assert_called_once()
        network_connect.assert_not_called()
        create_connection.assert_not_called()
        return operation_id, intent, outcome, response_calls, ats_calls

    def seed_typed_source_receipt(self, operation_id, intent, *, receipt_count, attempt=1):
        from packages.persistence.store import identity
        from services.discovery.sources.collect import configure_source

        with self.store.engine.connect() as connection:
            fingerprint = connection.execute(select(
                m.verified_route_discovery_intents.c.fingerprint,
            ).where(m.verified_route_discovery_intents.c.id == intent["id"])).scalar_one()
        collector_id = configure_source(
            self.store, "routesave", provider="greenhouse", preserve_existing=True,
        )
        endpoint = "https://boards-api.greenhouse.io/v1/boards/routesave/jobs"
        career_url = "https://routesave.example/careers"
        source_id = identity(
            "route-save-company", "greenhouse", "routesave", career_url,
        )
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_sources, {
                "id": source_id, "company_id": "route-save-company",
                "provider": "greenhouse", "tenant": "routesave", "endpoint": endpoint,
                "public_api_url": endpoint, "career_url": career_url,
                "collection_strategy": "API", "confidence": 0.99,
                "enabled": True, "discovered_automatically": True,
                "ats_tenant_id": "route-save-tenant", "collector_source_id": collector_id,
            })
            receipt = {
                "company_source_id": source_id,
                "provider": "greenhouse", "tenant": "routesave",
                "careers_url": career_url, "endpoint": endpoint,
                "discovery_method": "VERIFIED_OFFICIAL_ATS_BOARD",
                "independent_verification": True, "collection_strategy": "API",
                "discovery_request_id": intent["id"],
                "discovery_operation_id": operation_id,
                "discovery_authorization": "VERIFIED_ROUTE_TENANT",
                "verified_route_intent_id": intent["id"],
                "verified_route_intent_fingerprint": fingerprint,
                "source_route_id": intent["source_route_id"],
                "destination_route_id": intent["destination_route_id"],
                "discovery_attempt": attempt,
            }
            for _ in range(receipt_count):
                self.store._audit(connection, "route-save-company",
                                  "COMPANY_SOURCE_DISCOVERED", dict(receipt))

    def assert_bad_typed_receipt_blocks_before_client(self, request_id, *, receipt_count, attempt=1):
        import rq
        import socket
        import subprocess
        from workers.tasks import execute_operation

        operation_id, intent = self.create_approved_route_intent_operation(request_id)
        self.seed_typed_source_receipt(
            operation_id, intent, receipt_count=receipt_count, attempt=attempt,
        )
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient") as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        self.assertEqual(outcome["error_category"], "DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
        client.assert_not_called()
        network_connect.assert_not_called()
        create_connection.assert_not_called()

    def test_typed_existing_source_without_operation_receipt_blocks_before_client(self):
        self.assert_bad_typed_receipt_blocks_before_client(
            "worker-missing-enrollment-receipt", receipt_count=0,
        )

    def test_typed_duplicate_enrollment_receipts_block_before_client(self):
        self.assert_bad_typed_receipt_blocks_before_client(
            "worker-duplicate-enrollment-receipt", receipt_count=2,
        )

    def test_typed_wrong_attempt_enrollment_receipt_blocks_before_client(self):
        self.assert_bad_typed_receipt_blocks_before_client(
            "worker-wrong-attempt-enrollment-receipt", receipt_count=1, attempt=99,
        )

    def test_typed_worker_revalidates_mutated_route_before_client(self):
        operation_id, _intent = self.create_approved_route_intent_operation(
            "worker-mutated-route-before-client"
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == "route-save-aggregator",
            ).values(url="https://changed.example/jobs/req-7"))
        import rq
        import socket
        import subprocess
        from workers.tasks import execute_operation
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient") as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        self.assertEqual(outcome["error_category"], "VERIFIED_ROUTE_DISCOVERY_SNAPSHOT_CHANGED")
        client.assert_not_called()
        network_connect.assert_not_called()
        create_connection.assert_not_called()

    def test_typed_worker_revalidates_revoked_profile_before_client(self):
        operation_id, _intent = self.create_approved_route_intent_operation(
            "worker-revoked-profile-before-client"
        )
        updated_profile = self.store.profile(self.profile["id"])
        updated_profile["preferences"]["company_discovery"]["company_discovery_enabled"] = False
        self.store.save_profile(
            updated_profile, expected_version=self.profile_version,
            require_expected_version=True,
        )
        from services.automation.queue_pause import filter_paused_queue_rows
        with self.store.engine.connect() as connection:
            queued = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
            eligible = filter_paused_queue_rows(connection, [queued])
        self.assertEqual(
            [row["id"] for row in eligible], [operation_id],
            "stale typed-route refusals must reach the worker before switch pausing",
        )
        import rq
        import socket
        import subprocess
        from workers.tasks import execute_operation
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient") as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        self.assertEqual(outcome["error_category"], "VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
        client.assert_not_called()
        network_connect.assert_not_called()
        create_connection.assert_not_called()


    def test_typed_worker_revalidates_revoked_origin_before_client(self):
        operation_id, _intent = self.create_approved_route_intent_operation(
            "worker-revoked-origin-before-client"
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "route-save-company",
            ))
        import rq
        import socket
        import subprocess
        from workers.tasks import execute_operation
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient") as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        self.assertEqual(outcome["error_category"], "DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED")
        client.assert_not_called()
        network_connect.assert_not_called()
        create_connection.assert_not_called()

    def test_explicit_save_rechecks_and_persists_a_verified_route_without_selecting_it(self):
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()) as resolve:
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                )
                self.assertEqual(response.status_code, 201, response.text)
                first = response.json()
                self.assertEqual(first["status"], "RESOLVED_ATS_ROUTE")
                self.assertTrue(first["created"])
                self.assertEqual(first["route"]["provider"], "greenhouse")
                self.assertEqual(first["route"]["url"], self.verified_ats_result()["candidate_url"])
                self.assertEqual(resolve.call_count, 1)

                replay = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                )
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertFalse(replay.json()["created"])
                self.assertEqual(replay.json()["route"]["id"], first["route"]["id"])
                self.assertEqual(resolve.call_count, 2)

                detail = client.get(f"/jobs/route-save-job?profile_id={self.profile['id']}")
                self.assertEqual(detail.status_code, 200, detail.text)
                routes = {row["id"]: row for row in detail.json()["routes"]}
                self.assertEqual(set(routes), {"route-save-aggregator", first["route"]["id"]})
                self.assertEqual(routes[first["route"]["id"]]["authority"], "VERIFIED_ATS")
                self.assertFalse(routes[first["route"]["id"]]["preferred_by_profile"])
                self.assertTrue(routes["route-save-aggregator"]["authority"] == "AGGREGATOR")
                self.assertEqual(detail.json()["attributes"].get("source_resolution"), None)
        self.assertEqual(self.route_count(), 2)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == "route-save-job",
                m.audit.c.action == "APPLICATION_ROUTE_DESTINATION_SAVED",
            )).mappings().all()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["source_route_id"], "route-save-aggregator")
        self.assertEqual(events[0]["payload"]["destination_route_id"], first["route"]["id"])

    def test_read_only_route_check_never_persists_a_verified_destination(self):
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/resolve",
                )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "RESOLVED_ATS_ROUTE")
        self.assertEqual(self.route_count(), 1)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == "route-save-job",
                m.audit.c.action == "APPLICATION_ROUTE_DESTINATION_SAVED",
            )).scalar_one()
        self.assertEqual(events, 0)

    def test_unresolved_or_unverified_destination_is_not_saved(self):
        cases = [
            {"status": "UNRESOLVED"},
            {"status": "BLOCKED", "reason": "ROBOTS_DENIED"},
            {
                "status": "RESOLVED_ATS_ROUTE",
                "candidate_url": "https://boards.greenhouse.io/other/jobs/77",
                "provider": "greenhouse", "tenant": "other",
            },
            {
                "status": "RESOLVED_ATS_ROUTE",
                "candidate_url": "http://boards.greenhouse.io/routesave/jobs/78",
                "provider": "greenhouse", "tenant": "routesave",
            },
            {
                "status": "RESOLVED_ATS_ROUTE",
                "candidate_url": "https://boards.greenhouse.io/routesave/jobs/78?token=private",
                "provider": "greenhouse", "tenant": "routesave",
            },
            {
                "status": "RESOLVED_ATS_ROUTE",
                "candidate_url": "https://boards.greenhouse.io/routesave/jobs/"
                + ("x" * 2000),
                "provider": "greenhouse", "tenant": "routesave",
            },
        ]
        with patch("apps.api.main.resolve_aggregator_redirect", side_effect=cases):
            with self.client() as client:
                for _ in cases:
                    response = client.post(
                        "/jobs/route-save-job/routes/route-save-aggregator/"
                        "save-verified-destination",
                    )
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()["detail"], "ROUTE_DESTINATION_NOT_VERIFIED")
        self.assertEqual(self.route_count(), 1)

    def test_route_insert_conflict_reads_verified_winner_without_claiming_creation(self):
        import hashlib
        from packages.persistence.store import identity
        from services.dedupe.routes import qualify_route_authority, save_verified_redirect_destination

        destination_url = self.verified_ats_result()["candidate_url"]
        route_id = identity(
            "verified-redirect-route", "route-save-company", "route-save-job",
            "greenhouse", "routesave", destination_url,
        )
        requisition = "redirect-" + hashlib.sha256(
            f"route-save-job\n{destination_url}".encode("utf-8")
        ).hexdigest()[:48]

        class InsertRaceConnection:
            def __init__(self, connection):
                self.connection = connection
                self.seeded = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def execute(self, statement, *args, **kwargs):
                if (not self.seeded and getattr(statement, "is_insert", False)
                        and getattr(statement, "table", None) is m.routes):
                    self.seeded = True
                    self.connection.execute(m.routes.insert().values(
                        id=route_id, job_id="route-save-job", company_id="route-save-company",
                        provider="greenhouse", tenant="routesave", requisition=requisition,
                        url=destination_url,
                    ))
                return self.connection.execute(statement, *args, **kwargs)

        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                source = client.get(f"/jobs/route-save-job?profile_id={self.profile['id']}")
                self.assertEqual(source.status_code, 200, source.text)
                source_route = next(row for row in source.json()["routes"]
                                    if row["id"] == "route-save-aggregator")
            with self.store.engine.begin() as connection:
                saved = save_verified_redirect_destination(
                    InsertRaceConnection(connection), source_route, self.verified_ats_result(),
                )
                winner = connection.execute(select(m.routes).where(
                    m.routes.c.id == route_id,
                )).mappings().one()
                winner_authority = qualify_route_authority(connection, [dict(winner)])[0]["authority"]
        self.assertEqual(saved, {"route_id": route_id, "created": False})
        self.assertEqual(winner_authority, "VERIFIED_ATS")
        self.assertEqual(self.route_count(), 2)

    def test_matching_tenant_metadata_cannot_verify_a_different_url_identity(self):
        cases = [
            'https://boards.greenhouse.io/other/jobs/77',
            'https://boards.greenhouse.io/other/jobs/routesave',
            'https://other.example/routesave/jobs/77',
            'https://boards.greenhouse.io/routesave/../other/jobs/77',
            'https://boards.greenhouse.io/routesave/%2e%2e/other/jobs/77',
        ]
        with self.client() as client:
            for url in cases:
                with self.subTest(url=url), patch('apps.api.main.resolve_aggregator_redirect',
                        return_value={**self.verified_ats_result(), 'candidate_url': url}):
                    response = client.post('/jobs/route-save-job/routes/route-save-aggregator/'
                                           'save-verified-destination')
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()['detail'], 'ROUTE_DESTINATION_NOT_VERIFIED')
        self.assertEqual(self.route_count(), 1)

    def test_persisted_wrong_greenhouse_url_is_not_presented_as_verified(self):
        from services.dedupe.routes import load_job_routes
        with self.store.engine.begin() as connection:
            upsert(connection, m.routes, {'id': 'wrong-employer-route',
                'job_id': 'route-save-job', 'company_id': 'route-save-company',
                'provider': 'greenhouse', 'tenant': 'routesave', 'requisition': 'wrong-77',
                'url': 'https://boards.greenhouse.io/other/jobs/77'})
        route = next(row for row in load_job_routes(self.store, 'route-save-job')
                     if row['id'] == 'wrong-employer-route')
        self.assertEqual(route['authority'], 'UNKNOWN')

    def test_lever_save_and_readback_bind_the_current_regional_site(self):
        from services.dedupe.routes import load_job_routes
        posting = '00000000-0000-0000-0000-000000000001'
        with self.client() as client:
            for region, host, foreign in [('global', 'jobs.lever.co', 'jobs.eu.lever.co'),
                                          ('eu', 'jobs.eu.lever.co', 'jobs.lever.co')]:
                tenant = region + ':routesave'
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.company_ats_tenants).values(
                        provider='lever', tenant_identifier=tenant))
                result = {'status': 'RESOLVED_ATS_ROUTE', 'provider': 'lever', 'tenant': tenant,
                          'candidate_url': f'https://{host}/routesave/{posting}'}
                for url in (f'https://{foreign}/routesave/{posting}',
                            f'https://{host}/other/{posting}',
                            f'https://foreign.example/routesave/{posting}',
                            f'https://{host}:443/routesave/{posting}'):
                    with self.subTest(region=region, url=url), patch(
                            'apps.api.main.resolve_aggregator_redirect',
                            return_value={**result, 'candidate_url': url}):
                        response = client.post('/jobs/route-save-job/routes/route-save-aggregator/'
                                               'save-verified-destination')
                        self.assertEqual(response.status_code, 409, response.text)
                        with self.store.engine.begin() as connection:
                            upsert(connection, m.routes, {'id': 'invalid-stored-lever',
                                'job_id': 'route-save-job', 'company_id': 'route-save-company',
                                'provider': 'lever', 'tenant': tenant, 'requisition': 'invalid-lever',
                                'url': url}, replace=True)
                        self.assertEqual(next(row for row in load_job_routes(self.store, 'route-save-job')
                                              if row['id'] == 'invalid-stored-lever')['authority'], 'UNKNOWN')
                with patch('apps.api.main.resolve_aggregator_redirect', return_value=result):
                    response = client.post('/jobs/route-save-job/routes/route-save-aggregator/'
                                           'save-verified-destination')
                    self.assertEqual(response.status_code, 201, response.text)
                    saved_id = response.json()['route']['id']
                self.assertEqual(next(row for row in load_job_routes(self.store, 'route-save-job')
                                      if row['id'] == saved_id)['authority'], 'VERIFIED_ATS')

    def test_identity_evidence_revoked_during_recheck_blocks_route_creation(self):
        def revoke_tenant(_url, **_kwargs):
            with self.store.engine.begin() as connection:
                connection.execute(m.company_ats_tenants.delete().where(
                    m.company_ats_tenants.c.id == "route-save-tenant",
                ))
            return self.verified_ats_result()

        with patch("apps.api.main.resolve_aggregator_redirect", side_effect=revoke_tenant):
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "ROUTE_DESTINATION_NOT_VERIFIED")
        self.assertEqual(self.route_count(), 1)

    def test_only_a_route_belonging_to_the_requested_job_can_be_saved(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.routes, {
                "id": "route-save-known-ats", "job_id": "route-save-job",
                "company_id": "route-save-company", "provider": "greenhouse",
                "tenant": "routesave", "requisition": "req-7",
                "url": "https://boards.greenhouse.io/routesave/jobs/77",
            })
        with self.client() as client:
            missing = client.post(
                "/jobs/route-save-job/routes/foreign-route/save-verified-destination",
            )
            self.assertEqual(missing.status_code, 404)
            non_aggregator = client.post(
                "/jobs/route-save-job/routes/route-save-known-ats/save-verified-destination",
            )
            self.assertEqual(non_aggregator.status_code, 409)
        self.assertEqual(self.route_count(), 2)

    def test_full_save_phase_two_keeps_profile_share_through_intent_creation(self):
        from types import SimpleNamespace
        from sqlalchemy.dialects import postgresql
        from services.company_discovery import verified_route_intents

        profile_locks = []
        original_lock_query = verified_route_intents._lock_query

        def record_postgres_profile_lock(query, connection, lock, *, exclusive=False):
            if lock and any(table.name == m.profiles.name for table in query.get_final_froms()):
                postgres_query = original_lock_query(
                    query, SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                    lock, exclusive=exclusive,
                )
                profile_locks.append(str(postgres_query.compile(
                    dialect=postgresql.dialect(),
                )).rstrip())
            return original_lock_query(query, connection, lock, exclusive=exclusive)

        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "phase-two-profile-lock-mode"}
        intent_inserts = []

        def record_intent_insert(_connection, _cursor, statement, _parameters,
                                 _context, _executemany):
            if "INSERT INTO verified_route_discovery_intents" in statement:
                intent_inserts.append(statement.upper())

        event.listen(self.store.engine, "before_cursor_execute", record_intent_insert)
        with patch.object(verified_route_intents, "_lock_query",
                          side_effect=record_postgres_profile_lock), \
             patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            try:
                with self.client() as client:
                    response = client.post(path, json=body)
            finally:
                event.remove(self.store.engine, "before_cursor_execute", record_intent_insert)

        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verified_route_discovery_intent"]["state"],
                         "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(len(profile_locks), 2, profile_locks)
        self.assertTrue(all(statement.endswith("FOR SHARE") for statement in profile_locks),
                        profile_locks)
        self.assertEqual(len(intent_inserts), 1, intent_inserts)
        self.assertIn("ON CONFLICT DO NOTHING RETURNING", intent_inserts[0])

    def test_explicit_verified_route_save_creates_review_gated_typed_intent_and_stable_operation(self):
        request_id = "route-save-review-001"
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": request_id}
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(path, json=body)
                self.assertEqual(saved.status_code, 201, saved.text)
                first = saved.json()
                intent = first["verified_route_discovery_intent"]
                self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertFalse(intent["can_approve"])
                self.assertEqual(intent["profile_id"], self.profile["id"])
                self.assertEqual(intent["job_id"], "route-save-job")
                self.assertEqual(intent["source_route_id"], "route-save-aggregator")
                self.assertEqual(intent["destination_route_id"], first["route"]["id"])
                self.assertEqual(intent["provider"], "greenhouse")
                self.assertEqual(intent["tenant"], "routesave")

                replay = client.post(path, json=body)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertEqual(replay.json()["verified_route_discovery_intent"]["id"], intent["id"])
                self.assertEqual(replay.json()["route"]["id"], first["route"]["id"])

                read_path = (f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                             f"{request_id}?expected_profile_version={self.profile_version}")
                readback = client.get(read_path)
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["id"], intent["id"])
                self.assertTrue(readback.json()["can_approve"])
                self.assertEqual(client.get(
                    f"/profiles/foreign-profile/verified-route-discovery-intents/{request_id}"
                    f"?expected_profile_version={self.profile_version}").status_code, 404)

                from services.company_discovery.public_client import PublicFetchError
                from services.company_discovery.requests import authorize_discovery_request
                unapproved = {
                    "id": "unapproved-route-operation", "kind": "COMPANY_DISCOVER",
                    "entity_id": "route-save-company", "attempt_count": 1,
                    "params": {
                        "trigger_reason": "NEW_ATS_TENANT",
                        "verified_route_intent_id": intent["id"],
                        "discovery_request_id": intent["id"],
                        "profile_id": self.profile["id"],
                        "profile_version": self.profile_version,
                    },
                }
                with self.assertRaises(PublicFetchError):
                    authorize_discovery_request(self.store, unapproved)

                approved_path = (f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                                 f"{request_id}/approve")
                approved = client.post(approved_path, json={
                    "expected_profile_version": self.profile_version, "revision": 1,
                })
                self.assertEqual(approved.status_code, 200, approved.text)
                self.assertEqual(approved.json()["state"], "QUEUED")
                operation_id = approved.json()["operation_id"]
                replayed_approval = client.post(approved_path, json={
                    "expected_profile_version": self.profile_version, "revision": 1,
                })
                self.assertEqual(replayed_approval.status_code, 200, replayed_approval.text)
                self.assertEqual(replayed_approval.json()["operation_id"], operation_id)

        # Exercise the same claim-bound authorization used before client creation,
        # on bounded reads, and under the enrollment transaction; no worker runs.
        from workers.operations import claim
        from services.company_discovery.public_client import PublicFetchError
        from services.company_discovery.requests import authorize_discovery_request
        claimed = claim(self.store, operation_id)
        self.assertIsNotNone(claimed)
        with self.store.engine.connect() as connection:
            authorization = authorize_discovery_request(self.store, claimed, connection=connection)
        self.assertEqual(authorization["authorization"], "VERIFIED_ROUTE_TENANT")
        self.assertEqual(authorization["operation_id"], operation_id)
        malformed = copy.deepcopy(claimed)
        malformed["params"].pop("discovery_request_id")
        stripped = copy.deepcopy(claimed)
        stripped["params"].pop("discovery_request_id")
        stripped["params"].pop("verified_route_intent_id")
        stripped["params"].pop("verified_route_intent_fingerprint")
        stripped["params"].pop("discovery_request_revision")
        stripped["params"].pop("trigger_reason")
        from services.company_discovery.verified_route_intents import validate_typed_route_dispatch
        with self.store.engine.connect() as connection:
            with self.assertRaises(PublicFetchError):
                authorize_discovery_request(self.store, malformed, connection=connection)
            with self.assertRaises(ValueError):
                validate_typed_route_dispatch(connection, stripped)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == intent["destination_route_id"]).values(
                    url="https://boards.greenhouse.io/routesave/jobs/mutated"))
        with self.store.engine.connect() as connection:
            with self.assertRaises(PublicFetchError):
                authorize_discovery_request(self.store, claimed, connection=connection)

        with self.store.engine.connect() as connection:
            operations = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().all()
            legacy = connection.execute(select(m.company_discovery_requests)).mappings().all()
            intents = connection.execute(select(m.verified_route_discovery_intents)).mappings().all()
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["kind"], "COMPANY_DISCOVER")
        self.assertEqual(operations[0]["params"]["trigger_reason"], "NEW_ATS_TENANT")
        self.assertEqual(operations[0]["params"]["verified_route_intent_id"], intent["id"])
        self.assertEqual(legacy, [])
        self.assertEqual(len(intents), 1)

    def test_legacy_and_wrong_profile_saves_cannot_create_route_discovery_intents(self):
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                legacy = client.post(path)
                self.assertEqual(legacy.status_code, 201, legacy.text)
                wrong_profile = client.post(path, json={
                    "profile_id": "foreign-profile",
                    "expected_profile_version": self.profile_version,
                    "request_id": "wrong-profile-intent",
                })
                self.assertIn(wrong_profile.status_code, (404, 409, 422))
        with self.store.engine.connect() as connection:
            intents = connection.execute(select(m.verified_route_discovery_intents)).mappings().all()
            operations = connection.execute(select(m.operations)).mappings().all()
        self.assertEqual(intents, [])
        self.assertEqual(operations, [])

    def test_typed_wrong_profile_and_stale_scope_fail_before_redirect_resolver(self):
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        for body in (
            {"profile_id": "foreign-profile", "expected_profile_version": self.profile_version,
             "request_id": "pre-resolver-foreign"},
            {"profile_id": self.profile["id"], "expected_profile_version": "stale-version",
             "request_id": "pre-resolver-stale"},
        ):
            with self.subTest(profile_id=body["profile_id"], version=body["expected_profile_version"]), \
                    patch("apps.api.main.resolve_aggregator_redirect") as resolver:
                with self.client() as client:
                    response = client.post(path, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                resolver.assert_not_called()
        with patch("apps.api.main.resolve_aggregator_redirect") as resolver:
            with self.client() as client:
                mismatched = client.post(
                    "/jobs/another-job/routes/route-save-aggregator/save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": "pre-resolver-mismatched-job"},
                )
        self.assertEqual(mismatched.status_code, 404, mismatched.text)
        resolver.assert_not_called()

    def test_disabled_discovery_still_allows_typed_direct_employer_route_only_save(self):
        profile = self.store.profile(self.profile["id"])
        profile["preferences"].setdefault("company_discovery", {})[
            "company_discovery_enabled"] = False
        self.profile_version = self.store.save_profile(
            profile, expected_version=self.profile_version, require_expected_version=True,
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == "route-save-job",
                m.matches.c.profile_id == self.profile["id"],
            ).values(profile_version=self.profile_version))
        result = {
            "status": "RESOLVED_EMPLOYER_ROUTE",
            "candidate_url": "https://routesave.example/careers/req-7",
        }
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "disabled-discovery-direct-route"}
        with patch("apps.api.main.resolve_aggregator_redirect", return_value=result) as resolver:
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/save-verified-destination",
                    json=body,
                )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["route"]["url"], result["candidate_url"])
        self.assertIsNone(response.json()["verified_route_discovery_intent"])
        resolver.assert_called_once()
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 0)
        self.assertEqual(self.operation_count(), 0)

    def test_below_discovery_match_threshold_still_allows_typed_route_only_save(self):
        profile = self.store.profile(self.profile["id"])
        profile["preferences"].setdefault("company_discovery", {})[
            "minimum_match_for_discovery"] = 95
        profile["preferences"]["company_discovery"]["priority_match_for_discovery"] = 100
        self.profile_version = self.store.save_profile(
            profile, expected_version=self.profile_version, require_expected_version=True,
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == "route-save-job",
                m.matches.c.profile_id == self.profile["id"],
            ).values(profile_version=self.profile_version))
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "below-threshold-route-only"}
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()) as resolver:
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/save-verified-destination",
                    json=body,
                )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()["created"])
        self.assertEqual(response.json()["route"]["url"], self.verified_ats_result()["candidate_url"])
        self.assertIsNone(response.json()["verified_route_discovery_intent"])
        resolver.assert_called_once()
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 0)
        self.assertEqual(self.operation_count(), 0)

    def test_typed_profile_change_during_resolution_is_rechecked_before_route_write(self):
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "stale-after-resolution"}

        def change_profile_during_resolve(*_args, **_kwargs):
            profile = self.store.profile(self.profile["id"])
            profile["preferences"].setdefault("company_discovery", {})[
                "minimum_match_for_discovery"] = 61
            self.store.save_profile(
                profile, expected_version=self.profile_version,
                require_expected_version=True,
            )
            return self.verified_ats_result()

        with patch("apps.api.main.resolve_aggregator_redirect",
                   side_effect=change_profile_during_resolve) as resolver:
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/save-verified-destination",
                    json=body,
                )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
        resolver.assert_called_once()
        self.assertEqual(self.route_count(), 1)
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 0)
        self.assertEqual(self.operation_count(), 0)

    def test_fixture_mode_keeps_typed_save_route_only_without_enabling_collection(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.workspace_identity).where(
                m.workspace_identity.c.id == "workspace",
            ).values(operation_mode="FIXTURE"))
        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "fixture-route-only"}
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()) as resolver:
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/save-verified-destination",
                    json=body,
                )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(response.json()["verified_route_discovery_intent"])
        resolver.assert_called_once()
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 0)
        self.assertEqual(self.operation_count(), 0)

    def test_saved_pending_intent_reopens_by_scoped_route_and_approves_without_resolving(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "route-save-company"))
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "reopened-route-intent"}
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(path, json=body)
        self.assertEqual(saved.status_code, 201, saved.text)
        initial = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(initial["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertFalse(initial["can_approve"])
        self.assertEqual(self.operation_count(), 0)

        with self.store.engine.begin() as connection:
            upsert(connection, m.company_domains, {
                "id": "route-save-domain-restored", "company_id": "route-save-company",
                "domain": "routesave.example", "confidence": 0.99, "verified": True,
                "verification_method": "VERIFIED_EXISTING_DOMAIN",
                "first_seen_at": "2026-10-09T00:00:00Z",
                "last_verified_at": "2026-10-09T00:00:00Z",
                "evidence": ["SYNTHETIC_VERIFIED_EMPLOYER_DOMAIN"],
            })
        database_url = f"sqlite:///{(self.root / 'routes.db').as_posix()}"
        self.store.engine.dispose()
        self.store = Store(database_url)
        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        route_path = (f"/profiles/{self.profile['id']}/jobs/route-save-job/"
                      "routes/route-save-aggregator/verified-route-discovery-intents")
        with patch("apps.api.company_route_discovery.resolve_aggregator_redirect") as resolver:
            with self.client() as client:
                reopened = client.get(route_path, params={
                    "expected_profile_version": self.profile_version,
                })
                self.assertEqual(reopened.status_code, 200, reopened.text)
                receipts = reopened.json()
                self.assertEqual(len(receipts), 1)
                receipt = receipts[0]
                self.assertEqual(receipt["request_id"], "reopened-route-intent")
                self.assertTrue(receipt["can_approve"])
                self.assertEqual(receipt["destination_route_id"], initial["destination_route_id"])
                self.assertEqual(self.operation_count(), 0)
                stale = client.get(route_path, params={"expected_profile_version": "stale-version"})
                foreign = client.get(route_path.replace(self.profile["id"], "foreign-profile"), params={
                    "expected_profile_version": self.profile_version,
                })
                self.assertEqual(stale.status_code, 409, stale.text)
                self.assertEqual(foreign.status_code, 409, foreign.text)
                resolver.assert_not_called()
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == "route-save-aggregator",
                    ).values(url="https://changed.example/jobs/req-7"))
                mutated = client.get(route_path, params={
                    "expected_profile_version": self.profile_version,
                })
                self.assertEqual(mutated.status_code, 409, mutated.text)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == "route-save-aggregator",
                    ).values(url="https://board.example/jobs/req-7"))
                approved = client.post(
                    f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                    "reopened-route-intent/approve",
                    json={"expected_profile_version": self.profile_version,
                          "revision": receipt["revision"]},
                )
                self.assertEqual(approved.status_code, 200, approved.text)
                self.assertEqual(approved.json()["state"], "QUEUED")
                self.assertIsNotNone(approved.json()["operation_id"])
        self.assertEqual(self.operation_count(), 1)

    def test_unverified_employer_origin_stays_pending_and_cannot_enqueue(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "route-save-company"))
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "unproven-origin-intent"}
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(path, json=body)
                self.assertEqual(saved.status_code, 201, saved.text)
                intent = saved.json()["verified_route_discovery_intent"]
                self.assertFalse(intent["can_approve"])
                approve = client.post(
                    f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                    "unproven-origin-intent/approve",
                    json={"expected_profile_version": self.profile_version, "revision": 1},
                )
                self.assertEqual(approve.status_code, 409, approve.text)
                self.assertEqual(approve.json()["detail"],
                                 "VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN")
        with self.store.engine.connect() as connection:
            operations = connection.execute(select(m.operations)).mappings().all()
        self.assertEqual(operations, [])

    def test_exact_monitored_provider_tenant_coalesces_without_duplicate_intent(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_sources, {
                "id": "route-save-existing-source",
                "company_id": "route-save-company",
                "provider": "greenhouse", "tenant": "routesave",
                "endpoint": "https://boards.greenhouse.io/routesave",
                "discovered_automatically": True,
            })
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": "already-monitored-route"},
                )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verified_route_discovery_intent"], {
            "status": "ALREADY_MONITORED", "intent": None,
        })
        with self.store.engine.connect() as connection:
            intents = connection.execute(select(m.verified_route_discovery_intents)).mappings().all()
            operations = connection.execute(select(m.operations)).mappings().all()
        self.assertEqual(intents, [])
        self.assertEqual(operations, [])

    def test_distinct_monitored_tenant_does_not_block_new_verified_route_intent(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_sources, {
                "id": "route-save-other-tenant-source",
                "company_id": "route-save-company",
                "provider": "greenhouse", "tenant": "other-tenant",
                "endpoint": "https://boards.greenhouse.io/other-tenant",
                "discovered_automatically": True,
            })
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                response = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": "distinct-tenant-route"},
                )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verified_route_discovery_intent"]["state"],
                         "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(response.json()["verified_route_discovery_intent"]["tenant"],
                         "routesave")
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 1)

    def test_profile_policy_change_revokes_pending_route_intent_approval(self):
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": "revoked-policy-intent"},
                )
                self.assertEqual(saved.status_code, 201, saved.text)
                updated_profile = self.store.profile(self.profile["id"])
                updated_profile["preferences"]["company_discovery"]["company_discovery_enabled"] = False
                new_version = self.store.save_profile(
                    updated_profile, expected_version=self.profile_version,
                    require_expected_version=True,
                )
                self.assertNotEqual(new_version, self.profile_version)
                response = client.post(
                    f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                    "revoked-policy-intent/approve",
                    json={"expected_profile_version": self.profile_version, "revision": 1},
                )
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"], "VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
        self.assertEqual(self.store.count("worker_operations"), 0)

    def test_malformed_typed_operation_durably_blocks_before_client_or_transport(self):
        operation_id, intent = self.create_approved_route_intent_operation(
            "worker-malformed-route"
        )
        with self.store.engine.begin() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
            malformed = dict(operation["params"])
            for key in ("verified_route_intent_id", "verified_route_intent_fingerprint",
                        "discovery_request_id", "discovery_request_revision", "trigger_reason"):
                malformed.pop(key, None)
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(params=malformed))

        from services.company_discovery.public_client import PublicFetchError
        from workers.tasks import execute_operation
        from unittest.mock import call
        import socket
        import subprocess
        import rq

        client_calls = []

        def client_trap(*args, **kwargs):
            client_calls.append(call(*args, **kwargs))
            raise PublicFetchError("SYNTHETIC_CLIENT_TRAP")

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient", side_effect=client_trap) as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)

        self.assertEqual(outcome["status"], "BLOCKED")
        self.assertEqual(outcome["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(client_calls, [])
        client.assert_not_called()
        network_connect.assert_not_called()
        create_connection.assert_not_called()
        with self.store.engine.connect() as connection:
            durable = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual(durable["state"], "BLOCKED")
            self.assertEqual(durable["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
            intent_row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).mappings().one()
            self.assertEqual(intent_row["operation_id"], operation_id)

    def test_typed_worker_own_enrollment_receipt_allows_inventory_read_and_import(self):
        from packages.persistence.store import identity

        operation_id, intent, outcome, _employer_calls, ats_calls = (
            self.execute_typed_operation_with_fictional_board(
                "worker-owned-enrollment", "routesave"
            )
        )
        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertTrue(ats_calls)
        tenant_api = "https://boards-api.greenhouse.io/v1/boards/routesave"
        self.assertTrue(all(url == tenant_api or url.startswith(tenant_api + "/")
                            for url in ats_calls), ats_calls)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            intent_row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).mappings().one()
            sources = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == "route-save-company",
                m.company_sources.c.provider == "greenhouse",
                m.company_sources.c.tenant == "routesave",
            )).mappings().all()
            receipt_rows = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation_id,
            )).mappings().all()
            imported = connection.execute(select(func.count()).select_from(m.postings).where(
                m.postings.c.source == sources[0]["endpoint"],
            )).scalar_one()
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertEqual(intent_row["operation_id"], operation_id)
        self.assertEqual(len(sources), 1)
        self.assertEqual(len(receipt_rows), 1)
        self.assertEqual(receipt_rows[0]["payload"]["company_source_id"], sources[0]["id"])
        self.assertEqual(receipt_rows[0]["entity_id"], "route-save-company")
        self.assertEqual(receipt_rows[0]["payload"]["provider"], "greenhouse")
        self.assertEqual(receipt_rows[0]["payload"]["tenant"], "routesave")
        self.assertEqual(receipt_rows[0]["payload"]["source_route_id"], "route-save-aggregator")
        self.assertEqual(receipt_rows[0]["payload"]["destination_route_id"], intent["destination_route_id"])
        self.assertEqual(receipt_rows[0]["payload"]["discovery_attempt"], 1)
        self.assertEqual(sources[0]["collector_source_id"], identity("greenhouse", "routesave"))
        self.assertEqual(imported, 1)

    def test_typed_collect_revalidates_before_and_after_bound_source_locks(self):
        from services.company_discovery import ats_enrollment, verified_route_intents
        from services.company_discovery import source_host_locks
        from sqlalchemy.dialects import postgresql
        from types import SimpleNamespace

        events = {}
        active_typed_guard = {}
        original_authorize = verified_route_intents.authorize_verified_route_discovery_intent
        original_bound = ats_enrollment.bound_company_source
        original_lock_query = verified_route_intents._lock_query
        original_host_lock = source_host_locks.lock_company_source_hosts

        def record_postgres_profile_lock(query, connection, lock, *, exclusive=False):
            if (lock and active_typed_guard.get(connection)
                    and any(table.name == m.profiles.name for table in query.get_final_froms())):
                postgres_query = original_lock_query(
                    query, SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                    lock, exclusive=exclusive,
                )
                sql = str(postgres_query.compile(dialect=postgresql.dialect())).rstrip()
                events.setdefault(connection, []).append(("profile_lock", sql))
            return original_lock_query(query, connection, lock, exclusive=exclusive)

        def record_authorization(store, operation, connection, **kwargs):
            events.setdefault(connection, []).append("typed_guard")
            locked = bool(kwargs.get("lock"))
            events[connection].append(("typed_guard_enter", locked))
            active_typed_guard[connection] = locked
            try:
                return original_authorize(store, operation, connection, **kwargs)
            finally:
                events[connection].append("typed_guard_exit")
                active_typed_guard.pop(connection, None)

        def record_bound_source(store, connection, source, **kwargs):
            events.setdefault(connection, []).append("bound_source")
            return original_bound(store, connection, source, **kwargs)

        def record_host_lock(connection, hosts):
            if active_typed_guard.get(connection):
                events.setdefault(connection, []).append("host_fence")
            return original_host_lock(connection, hosts)

        with patch.object(verified_route_intents,
                          "authorize_verified_route_discovery_intent",
                          side_effect=record_authorization), \
             patch.object(verified_route_intents, "_lock_query",
                          side_effect=record_postgres_profile_lock), \
             patch.object(source_host_locks, "lock_company_source_hosts",
                          side_effect=record_host_lock), \
             patch.object(ats_enrollment, "bound_company_source",
                          side_effect=record_bound_source):
            _operation_id, _intent, outcome, _employer_calls, ats_calls = (
                self.execute_typed_operation_with_fictional_board(
                    "worker-typed-import-lock-order", "routesave"
                )
            )

        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertTrue(ats_calls)
        self.assertTrue(any(
            "bound_source" in sequence
            and any(index < sequence.index("bound_source")
                    for index, event in enumerate(sequence) if event == "typed_guard")
            and any(index > sequence.index("bound_source")
                    for index, event in enumerate(sequence) if event == "typed_guard")
            for sequence in events.values()
        ), events)
        locked_authorizations = []
        for sequence in events.values():
            current = None
            for event in sequence:
                if isinstance(event, tuple) and event[0] == "typed_guard_enter":
                    current = [] if event[1] else None
                elif event == "typed_guard_exit":
                    if current is not None:
                        locked_authorizations.append(current)
                    current = None
                elif current is not None:
                    current.append(event)
        self.assertTrue(locked_authorizations, events)
        for sequence in locked_authorizations:
            profile_locks = [event[1] for event in sequence
                             if isinstance(event, tuple) and event[0] == "profile_lock"]
            host_positions = [index for index, event in enumerate(sequence)
                              if event == "host_fence"]
            self.assertTrue(profile_locks, sequence)
            self.assertTrue(host_positions, sequence)
            self.assertTrue(all(sql.endswith("FOR SHARE") for sql in profile_locks),
                            profile_locks)
            first_host = min(host_positions)
            self.assertTrue(all(index < first_host for index, event in enumerate(sequence)
                                if isinstance(event, tuple) and event[0] == "profile_lock"),
                            sequence)

        # The PostgreSQL row-lock mode corresponding to a profile FK check is
        # KEY SHARE; SHARE remains compatible with it and blocks profile writes.
        key_share_sql = str(select(m.profiles).with_for_update(
            read=True, key_share=True,
        ).compile(dialect=postgresql.dialect())).rstrip()
        profile_update_sql = str(update(m.profiles).where(
            m.profiles.c.id == self.profile["id"],
        ).values(version=m.profiles.c.version + 1).compile(
            dialect=postgresql.dialect(),
        )).rstrip()
        self.assertTrue(key_share_sql.endswith("FOR KEY SHARE"), key_share_sql)
        self.assertIn("UPDATE career_profiles", profile_update_sql)

    def test_typed_collect_revocation_after_fetch_blocks_before_posting_import(self):
        from services.discovery.sources import collect

        def mutate_source_route():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.routes).where(
                    m.routes.c.id == "route-save-aggregator",
                ).values(url="https://changed.example/jobs/req-7"))

        original_prepare = collect._prepare_aggregator_bootstrap_hints

        def revoke_after_normalization(*args, **kwargs):
            result = original_prepare(*args, **kwargs)
            mutate_source_route()
            return result

        with patch.object(collect, "_prepare_aggregator_bootstrap_hints",
                          side_effect=revoke_after_normalization):
            operation_id, intent, outcome, _employer_calls, ats_calls = (
                self.execute_typed_operation_with_fictional_board(
                    "worker-typed-import-revoked-after-fetch", "routesave",
                )
            )

        self.assertTrue(ats_calls)
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            intent_row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).mappings().one()
            posting_count = connection.execute(select(func.count()).select_from(m.postings)).scalar_one()
            receipts = connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation_id,
            )).scalar_one()
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(intent_row["operation_id"], operation_id)
        self.assertEqual(posting_count, 0)
        self.assertEqual(receipts, 1)

    def test_route_save_profile_lock_is_share_compatible_with_match_foreign_key(self):
        from sqlalchemy.dialects import postgresql
        from types import SimpleNamespace
        from services.company_discovery import verified_route_intents

        profile_locks = []
        original_lock_query = verified_route_intents._lock_query

        def record_postgres_lock(query, connection, lock, *, exclusive=False):
            if lock and any(table.name == m.profiles.name for table in query.get_final_froms()):
                postgres_query = original_lock_query(
                    query, SimpleNamespace(
                        dialect=SimpleNamespace(name="postgresql"),
                    ), lock, exclusive=exclusive,
                )
                profile_locks.append(str(postgres_query.compile(
                    dialect=postgresql.dialect(),
                )).rstrip())
            return original_lock_query(query, connection, lock, exclusive=exclusive)

        with self.store.engine.connect() as connection, patch.object(
                verified_route_intents, "_lock_query", side_effect=record_postgres_lock):
            eligible = verified_route_intents.validate_verified_route_save_scope(
                connection, self.store, profile_id=self.profile["id"],
                profile_version=self.profile_version, job_id="route-save-job",
                source_route_id="route-save-aggregator", lock=True,
            )

        self.assertTrue(eligible)
        self.assertEqual(len(profile_locks), 1)
        self.assertTrue(profile_locks[0].endswith("FOR SHARE"), profile_locks[0])

    @unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                         "Requires guarded disposable PostgreSQL")
    def test_postgres_route_save_locks_source_before_match_and_missing_match_is_ineligible(self):
        """Exercise the PostgreSQL lock order and the missing-match false branch."""
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, text
        from uuid import uuid4
        from services.company_discovery import verified_route_intents
        from tests.integration.test_lever_form_review_flow import _disposable_postgres_url

        url = _disposable_postgres_url(os.environ["MJOBS_TEST_POSTGRES_URL"])
        schema = "mjobs_route_save_" + uuid4().hex
        admin = create_engine(url)
        pg_store = None
        suffix = uuid4().hex
        profile = copy.deepcopy(PROFILE)
        profile["id"] = f"route-save-pg-{suffix}"
        company_id = f"route-save-pg-company-{suffix}"
        job_id = f"route-save-pg-job-{suffix}"
        route_id = f"route-save-pg-route-{suffix}"
        match_id = f"route-save-pg-match-{suffix}"
        try:
            with admin.begin() as connection:
                connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            database_url = url.update_query_dict({
                "options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=30000",
            }).render_as_string(hide_password=False)
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": database_url}):
                command.upgrade(Config("alembic.ini"), "head")
            pg_store = Store(database_url)
            pg_store.bind_workspace_mode("PERSONAL")
            pg_store.save_profile(profile)
            profile_version = pg_store.profile(profile["id"])["version"]
            with pg_store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": company_id, "name": "Synthetic Route Save Employer",
                    "domain": f"{suffix}.example.invalid",
                })
                upsert(connection, m.jobs, {
                    "id": job_id, "company_id": company_id,
                    "requisition": suffix, "title": "Synthetic Systems Engineer",
                    "description": "Synthetic route-save lock test.", "skills": [],
                    "location": "Remote", "remote_type": "REMOTE", "attributes": {},
                })
                upsert(connection, m.routes, {
                    "id": route_id, "job_id": job_id, "company_id": company_id,
                    "provider": "job-board", "tenant": "", "requisition": suffix,
                    "url": f"https://board.example.invalid/{suffix}",
                })
                upsert(connection, m.matches, {
                    "id": match_id, "job_id": job_id, "profile_id": profile["id"],
                    "profile_version": profile_version, "score": 91,
                    "missing": [], "components": {},
                })

            lock_steps = []
            original_lock_query = verified_route_intents._lock_query

            def record_lock(query, connection, lock, *, exclusive=False):
                if lock:
                    tables = {table.name for table in query.get_final_froms()}
                    lock_steps.append((tables, exclusive))
                return original_lock_query(query, connection, lock, exclusive=exclusive)

            with patch.object(verified_route_intents, "_lock_query", side_effect=record_lock):
                with pg_store.engine.begin() as connection:
                    eligible = verified_route_intents.validate_verified_route_save_scope(
                        connection, pg_store, profile_id=profile["id"],
                        profile_version=profile_version, job_id=job_id,
                        source_route_id=route_id, lock=True,
                    )
            self.assertTrue(eligible)
            route_lock_index = next(i for i, (tables, exclusive) in enumerate(lock_steps)
                                    if m.routes.name in tables and exclusive)
            match_lock_index = next(i for i, (tables, exclusive) in enumerate(lock_steps)
                                    if m.matches.name in tables and not exclusive)
            self.assertLess(route_lock_index, match_lock_index, lock_steps)

            with pg_store.engine.begin() as connection:
                connection.execute(m.matches.delete().where(m.matches.c.id == match_id))
            with pg_store.engine.begin() as connection:
                self.assertFalse(verified_route_intents.validate_verified_route_save_scope(
                    connection, pg_store, profile_id=profile["id"],
                    profile_version=profile_version, job_id=job_id,
                    source_route_id=route_id, lock=True,
                ))
        finally:
            if pg_store is not None:
                pg_store.engine.dispose()
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            admin.dispose()

    def test_typed_worker_refuses_substituted_board_before_source_or_feed_enrollment(self):
        operation_id, intent, outcome, _employer_calls, ats_calls = (
            self.execute_typed_operation_with_fictional_board(
                "worker-wrong-board", "other-board", public_feed=True
            )
        )
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        self.assertEqual(outcome["error_category"], "VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")
        self.assertEqual(ats_calls, [])
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            intent_row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).mappings().one()
            sources = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == "route-save-company",
            )).mappings().all()
            receipts = connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation_id,
            )).scalar_one()
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(intent_row["operation_id"], operation_id)
        self.assertEqual(sources, [])
        self.assertEqual(receipts, 0)

    def test_typed_worker_does_not_fall_back_to_public_feed_without_approved_board(self):
        operation_id, intent, outcome, employer_calls, ats_calls = (
            self.execute_typed_operation_with_fictional_board(
                "worker-unapproved-public-feed", "", public_feed=True
            )
        )
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        self.assertEqual(outcome["error_category"], "VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")
        self.assertEqual(employer_calls, [
            "https://routesave.example", "https://routesave.example/careers",
        ])
        self.assertEqual(ats_calls, [])
        self.assertEqual(self.store.count("company_job_sources"), 0)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            intent_row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).mappings().one()
            receipts = connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation_id,
            )).scalar_one()
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(intent_row["operation_id"], operation_id)
        self.assertEqual(receipts, 0)

    def test_legacy_new_ats_tenant_reason_without_typed_link_keeps_existing_client_path(self):
        from workers.dispatch import enqueue_operation
        from services.company_discovery.public_client import PublicFetchError
        from workers.tasks import execute_operation
        import socket
        import subprocess
        import rq

        with self.store.engine.begin() as connection:
            operation_id = enqueue_operation(
                self.store, "COMPANY_DISCOVER", "route-save-company",
                {"candidate": {
                    "company_name": "Route Save Employer",
                    "company_website": "https://routesave.example",
                }, "fetch_mode": "PUBLIC_HTTPS", "trigger_reason": "NEW_ATS_TENANT",
                 "profile_id": self.profile["id"]},
                connection=connection, task_key="legacy-route-trigger-fixture",
            )
        client_calls = []

        def client_trap(*args, **kwargs):
            client_calls.append((args, kwargs))
            raise PublicFetchError("SYNTHETIC_CLIENT_TRAP")

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient", side_effect=client_trap) as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)

        self.assertEqual(outcome["status"], "BLOCKED")
        self.assertEqual(outcome["error_category"], "SYNTHETIC_CLIENT_TRAP")
        self.assertEqual(len(client_calls), 1)
        client.assert_called_once()
        network_connect.assert_not_called()
        create_connection.assert_not_called()

    def test_ordinary_revision_bound_request_keeps_existing_client_path(self):
        from services.company_discovery.requests import (
            approve_discovery_request, authorize_discovery_request, record_discovery_request,
        )
        from services.company_discovery.public_client import PublicFetchError
        from workers.tasks import execute_operation
        import socket
        import subprocess
        import rq

        with self.store.engine.begin() as connection:
            upsert(connection, m.company_sources, {
                "id": "ordinary-source", "company_id": "route-save-company",
                "provider": "rss", "tenant": "", "endpoint": "https://routesave.example/jobs",
                "discovered_automatically": True,
            })
            upsert(connection, m.postings, {
                "id": "ordinary-posting", "job_id": "route-save-job",
                "source": "ordinary-source", "source_job_id": "ordinary-job-1",
                "source_url": "https://routesave.example/jobs/1",
                "application_url": "https://routesave.example/apply/1", "raw": {},
                "fetched_at": "2026-10-09T00:00:00Z",
            })
            upsert(connection, m.posting_snapshots, {
                "id": "ordinary-snapshot", "posting_id": "ordinary-posting",
                "raw": {}, "sha256": "0" * 64, "retrieved_at": "2026-10-09T00:00:00Z",
            })
            upsert(connection, m.source_quality_observations, {
                "id": "ordinary-quality", "company_source_id": "ordinary-source",
                "source_endpoint": "https://routesave.example/jobs",
                "observed_at": "2026-10-09T00:00:00Z", "succeeded": True, "available": True,
            })
            upsert(connection, m.posting_value_candidates, {
                "id": "ordinary-candidate", "posting_id": "ordinary-posting",
                "posting_snapshot_id": "ordinary-snapshot", "company_source_id": "ordinary-source",
                "quality_observation_id": "ordinary-quality", "observed_at": "2026-10-09T00:00:00Z",
                "normalized": {"attributes": {"source_endpoint": "https://routesave.example/jobs"}},
                "application_url": "https://routesave.example/apply/1",
            })
            connection.execute(update(m.jobs).where(m.jobs.c.id == "route-save-job").values(
                attributes={"source_resolution": {"selected_candidate_id": "ordinary-candidate"}}))
            request_id = record_discovery_request(
                connection, "route-save-job", self.store.profile(self.profile["id"]),
                explicit_reason="USER_SAVED_COMPANY",
            )
        self.assertIsNotNone(request_id)
        with self.store.engine.connect() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == request_id)).mappings().one())
        if request["state"] != "QUEUED":
            queued = approve_discovery_request(
                self.store, request_id, "https://routesave.example/careers", revision=request["revision"],
            )
            operation_id = queued["operation_id"]
        else:
            operation_id = request["operation_id"]
        with self.store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(operation["params"]["discovery_request_id"], request_id)
        self.assertEqual(operation["params"]["discovery_request_revision"], request["revision"])
        self.assertNotIn("verified_route_intent_id", operation["params"])
        self.assertEqual(authorize_discovery_request(self.store, operation)["company_id"],
                         "route-save-company")

        def client_trap(*args, **kwargs):
            raise PublicFetchError("SYNTHETIC_CLIENT_TRAP")

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient", side_effect=client_trap) as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["error_category"], "SYNTHETIC_CLIENT_TRAP")
        client.assert_called_once()
        network_connect.assert_not_called()
        create_connection.assert_not_called()

    def test_forged_typed_marker_durably_blocks_before_client(self):
        operation_id, intent = self.create_approved_route_intent_operation(
            "worker-forged-route-marker"
        )
        with self.store.engine.begin() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
            forged = dict(operation["params"])
            forged["verified_route_intent_fingerprint"] = "forged-fingerprint"
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(params=forged))

        from workers.tasks import execute_operation
        import socket
        import subprocess
        import rq
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient") as client, \
             patch("socket.socket.connect", side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["status"], "BLOCKED")
        self.assertEqual(outcome["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        client.assert_not_called()
        network_connect.assert_not_called()
        create_connection.assert_not_called()
        with self.store.engine.connect() as connection:
            durable = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual(durable["state"], "BLOCKED")
            linked = connection.execute(select(m.verified_route_discovery_intents.c.operation_id).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).scalar_one()
            self.assertEqual(linked, operation_id)

    def test_dismissed_intent_retries_return_the_same_receipt(self):
        request_id = "dismiss-replay-route"
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": request_id},
                )
                self.assertEqual(saved.status_code, 201, saved.text)
                path = (f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"{request_id}/dismiss")
                first = client.post(path, json={
                    "expected_profile_version": self.profile_version, "revision": 1,
                })
                replay = client.post(path, json={
                    "expected_profile_version": self.profile_version, "revision": 1,
                })
                current_revision_replay = client.post(path, json={
                    "expected_profile_version": self.profile_version, "revision": 2,
                })
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(current_revision_replay.status_code, 200, current_revision_replay.text)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(first.json(), current_revision_replay.json())
        self.assertEqual(first.json()["state"], "DISMISSED")

    def test_coalesced_approval_retries_return_the_same_receipt(self):
        request_id = "coalesced-replay-route"
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                saved = client.post(
                    "/jobs/route-save-job/routes/route-save-aggregator/"
                    "save-verified-destination",
                    json={"profile_id": self.profile["id"],
                          "expected_profile_version": self.profile_version,
                          "request_id": request_id},
                )
                self.assertEqual(saved.status_code, 201, saved.text)
                with self.store.engine.begin() as connection:
                    upsert(connection, m.company_sources, {
                        "id": "route-save-coalesced-source",
                        "company_id": "route-save-company",
                        "provider": "greenhouse", "tenant": "routesave",
                        "endpoint": "https://boards.greenhouse.io/routesave",
                        "discovered_automatically": True,
                    })
                path = (f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"{request_id}/approve")
                first = client.post(path, json={
                    "expected_profile_version": self.profile_version, "revision": 1,
                })
                replay = client.post(path, json={
                    "expected_profile_version": self.profile_version, "revision": 1,
                })
                current_revision_replay = client.post(path, json={
                    "expected_profile_version": self.profile_version, "revision": 2,
                })
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(current_revision_replay.status_code, 200, current_revision_replay.text)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(first.json(), current_revision_replay.json())
        self.assertEqual(first.json()["state"], "COALESCED")
        self.assertIsNone(first.json()["operation_id"])
        self.assertEqual(self.store.count("worker_operations"), 0)

    def test_same_route_pair_with_different_request_id_returns_conflict(self):
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with self.client() as client:
                first = client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": "route-pair-first-request",
                })
                conflict = client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": "route-pair-second-request",
                })
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["detail"],
                         "VERIFIED_ROUTE_DISCOVERY_ROUTE_PAIR_REQUEST_CONFLICT")
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 1)

    def test_same_request_id_for_distinct_route_pair_returns_conflict(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.routes, {
                "id": "route-save-aggregator-alt", "job_id": "route-save-job",
                "company_id": "route-save-company", "provider": "job-board",
                "tenant": "", "requisition": "req-7-alt",
                "url": "https://board.example/jobs/req-7-alt",
            })
        request_id = "shared-request-distinct-pair"
        paths = [
            "/jobs/route-save-job/routes/route-save-aggregator/save-verified-destination",
            "/jobs/route-save-job/routes/route-save-aggregator-alt/save-verified-destination",
        ]

        def save(path):
            with self.client() as client:
                return client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": request_id,
                })

        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(save, paths))

        self.assertEqual(sorted(response.status_code for response in responses), [201, 409])
        conflict = next(response for response in responses if response.status_code == 409)
        self.assertEqual(conflict.json()["detail"],
                         "VERIFIED_ROUTE_DISCOVERY_REQUEST_CONFLICT")
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 1)

    def test_intent_insert_race_is_read_back_as_controlled_request_conflict(self):
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "intent-insert-race-request"}
        injected = []

        def insert_concurrent_winner(_connection, cursor, statement, parameters,
                                     context, _executemany):
            if (injected or "INSERT INTO verified_route_discovery_intents" not in statement):
                return
            ordered = list(parameters)
            fingerprint_index = context.compiled.positiontup.index("fingerprint")
            ordered[fingerprint_index] = "f" * 64
            injected.append(True)
            # Seed a synthetic concurrent row immediately before the real
            # atomic insert so its ON CONFLICT path and winner readback run.
            cursor.execute(statement, tuple(ordered))

        event.listen(self.store.engine, "before_cursor_execute", insert_concurrent_winner)
        try:
            with patch("apps.api.main.resolve_aggregator_redirect",
                       return_value=self.verified_ats_result()):
                with self.client() as client:
                    response = client.post(path, json=body)
        finally:
            event.remove(self.store.engine, "before_cursor_execute", insert_concurrent_winner)

        self.assertEqual(injected, [True])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"],
                         "VERIFIED_ROUTE_DISCOVERY_REQUEST_CONFLICT")
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 0)

    def test_distinct_route_pairs_with_distinct_request_ids_both_create_intents(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.routes, {
                "id": "route-save-aggregator-alt", "job_id": "route-save-job",
                "company_id": "route-save-company", "provider": "job-board",
                "tenant": "", "requisition": "req-7-alt",
                "url": "https://board.example/jobs/req-7-alt",
            })
        paths = [
            "/jobs/route-save-job/routes/route-save-aggregator/save-verified-destination",
            "/jobs/route-save-job/routes/route-save-aggregator-alt/save-verified-destination",
        ]

        def save(index_and_path):
            index, path = index_and_path
            with self.client() as client:
                return client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": f"distinct-pair-request-{index}",
                })

        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=self.verified_ats_result()):
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(save, enumerate(paths)))

        self.assertEqual(sorted(response.status_code for response in responses), [200, 201])
        intent_ids = [response.json()["verified_route_discovery_intent"]["id"]
                      for response in responses]
        self.assertEqual(len(set(intent_ids)), 2)
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 2)

    def test_concurrent_same_request_save_replays_one_route_intent(self):
        barrier = Barrier(2)

        def resolver(_url, **_kwargs):
            barrier.wait(timeout=5)
            return self.verified_ats_result()

        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "concurrent-route-save-request"}

        def save_once():
            with self.client() as client:
                return client.post(path, json=body)

        with patch("apps.api.main.resolve_aggregator_redirect", side_effect=resolver):
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(lambda _index: save_once(), range(2)))

        self.assertEqual(sorted(response.status_code for response in responses), [200, 201])
        intents = [response.json()["verified_route_discovery_intent"] for response in responses]
        self.assertEqual(intents[0]["id"], intents[1]["id"])
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 1)

    def test_concurrent_route_pair_with_different_request_ids_returns_conflict_not_500(self):
        barrier = Barrier(2)

        def resolver(_url, **_kwargs):
            barrier.wait(timeout=5)
            return self.verified_ats_result()

        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        request_ids = ["concurrent-route-pair-a", "concurrent-route-pair-b"]

        def save_once(request_id):
            with self.client() as client:
                return client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": request_id,
                })

        with patch("apps.api.main.resolve_aggregator_redirect", side_effect=resolver):
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(save_once, request_ids))

        self.assertEqual(sorted(response.status_code for response in responses), [201, 409])
        conflict = next(response for response in responses if response.status_code == 409)
        self.assertEqual(conflict.json()["detail"],
                         "VERIFIED_ROUTE_DISCOVERY_ROUTE_PAIR_REQUEST_CONFLICT")
        self.assertEqual(self.store.count("verified_route_discovery_intents"), 1)

    def read_route_intent_outcome_through_api(self, request_id):
        route_path = (f"/profiles/{self.profile['id']}/jobs/route-save-job/"
                      "routes/route-save-aggregator/verified-route-discovery-intents")
        single_path = (f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                       f"{request_id}")
        params = {"expected_profile_version": self.profile_version}
        with patch("apps.api.company_route_discovery.resolve_aggregator_redirect") as resolver:
            with self.client() as client:
                listed = client.get(route_path, params=params)
                single = client.get(single_path, params=params)
            resolver.assert_not_called()
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(single.status_code, 200, single.text)
        self.assertEqual(len(listed.json()), 1)
        self.assertEqual(listed.json()[0]["outcome"], single.json()["outcome"])
        return single.json()

    def test_approved_route_intent_outcome_is_read_back_through_mounted_api_after_worker_refusal(self):
        operation_id, intent = self.create_approved_route_intent_operation(
            "outcome-refused-route"
        )
        queued = self.read_route_intent_outcome_through_api("outcome-refused-route")
        self.assertEqual(queued["state"], "QUEUED")
        self.assertEqual(queued["operation_id"], operation_id)
        self.assertEqual(queued["outcome"]["status"], "queued")
        self.assertIsNone(queued["outcome"]["reason"])

        # Revoke the verified employer origin after approval. The worker's own
        # authorization then refuses before any client exists, and the operation
        # parameters stay intact so the intent link remains provable.
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "route-save-company"))

        from services.company_discovery.public_client import PublicFetchError
        from workers.tasks import execute_operation
        import rq

        def client_trap(*args, **kwargs):
            raise PublicFetchError("SYNTHETIC_CLIENT_TRAP")

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient", side_effect=client_trap) as client, \
             patch("socket.create_connection", side_effect=AssertionError("network trap")), \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess trap")), \
             patch.object(rq.Queue, "enqueue", side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        self.assertEqual(outcome["status"], "BLOCKED", outcome)
        client.assert_not_called()

        refused = self.read_route_intent_outcome_through_api("outcome-refused-route")
        self.assertEqual(refused["state"], "QUEUED")
        self.assertEqual(refused["outcome"], {
            "status": "refused",
            "reason": "DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED",
            "operation_state": "BLOCKED",
            "updated_at": refused["outcome"]["updated_at"],
        })
        self.assertIsNotNone(refused["outcome"]["updated_at"])

        with self.client() as client:
            foreign = client.get(
                "/profiles/foreign-profile/verified-route-discovery-intents/outcome-refused-route",
                params={"expected_profile_version": self.profile_version},
            )
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertNotIn("outcome", foreign.text)
        self.assertNotIn("DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED", foreign.text)

    def test_approved_route_intent_outcome_reports_succeeded_failed_stale_and_unknown_states(self):
        cases = [
            ("outcome-succeeded-route", {"state": "COMPLETED", "error": None}, "succeeded", None),
            ("outcome-failed-route", {"state": "FAILED", "error": "NETWORK_ERROR"}, "failed",
             "NETWORK_ERROR"),
            ("outcome-unsafe-route", {"state": "FAILED", "error": "https://private.example/x y"},
             "failed", "UNRECOGNIZED_FAILURE"),
            ("outcome-stale-route", {"state": "RUNNING",
                                     "lease_expires_at": "2026-01-01T00:00:00Z"}, "stale", None),
            ("outcome-running-route", {"state": "RUNNING",
                                       "lease_expires_at": "2099-01-01T00:00:00Z"}, "running", None),
            ("outcome-unknown-route", {"state": "RECOVERING"}, "unknown", None),
        ]
        operation_id, _ = self.create_approved_route_intent_operation("outcome-state-route")
        for _request_id, values, status, reason in cases:
            with self.subTest(status=status):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation_id).values(
                            {"error": None, "lease_expires_at": None, **values}))
                outcome = self.read_route_intent_outcome_through_api("outcome-state-route")["outcome"]
                self.assertEqual(outcome["status"], status)
                self.assertEqual(outcome["reason"], reason)
                self.assertEqual(outcome["operation_state"], values["state"])
                self.assertNotIn("https://private.example", str(outcome))

    def test_typed_save_for_every_resolver_supported_provider_persists_route(self):
        # Every host family the redirect resolver can verify must save (201).
        # Structurally tenant-qualified providers create a reviewed discovery
        # intent; hosts without an exact structural identity still report an
        # explicit unavailable outcome rather than rolling the route save back.
        from services.dedupe.route_redirects import ATS_HOSTS
        from services.company_discovery.verified_route_intents import DISCOVERY_PROVIDERS
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        with self.store.engine.begin() as connection:
            for provider in ATS_HOSTS:
                if provider == "greenhouse":
                    continue
                upsert(connection, m.company_ats_tenants, {
                    "id": f"route-save-tenant-{provider}",
                    "company_id": "route-save-company",
                    "provider": provider,
                    "tenant_identifier": ("global:routesave" if provider == "lever"
                                          else "routesave"),
                    "organization_identifier": "", "board_identifier": "",
                    "confidence": 0.95, "evidence": ["PUBLIC_API_BOARD"],
                    "first_seen_at": "2026-10-09T00:00:00Z",
                    "last_seen_at": "2026-10-09T00:00:00Z",
                })
        with self.client() as client:
            for provider in sorted(ATS_HOSTS):
                with self.subTest(provider=provider):
                    host = ("jobs.lever.co" if provider == "lever"
                            else sorted(ATS_HOSTS[provider])[0].replace("*.", "routesave."))
                    tenant = "global:routesave" if provider == "lever" else "routesave"
                    path_tail = ("00000000-0000-0000-0000-000000000001" if provider == "lever"
                                 else "jobs/77")
                    result = {
                        "status": "RESOLVED_ATS_ROUTE",
                        "candidate_url": f"https://{host}/routesave/{path_tail}",
                        "provider": provider, "tenant": tenant,
                    }
                    before = self.route_count()
                    with patch("apps.api.main.resolve_aggregator_redirect", return_value=result):
                        saved = client.post(path, json={
                            "profile_id": self.profile["id"],
                            "expected_profile_version": self.profile_version,
                            "request_id": f"typed-provider-{provider}",
                        })
                    self.assertEqual(saved.status_code, 201, f"{provider}: {saved.text}")
                    self.assertTrue(saved.json()["created"])
                    self.assertEqual(saved.json()["route"]["provider"], provider)
                    self.assertEqual(self.route_count(), before + 1)
                    discovery = saved.json()["verified_route_discovery_intent"]
                    if provider in DISCOVERY_PROVIDERS:
                        self.assertEqual(discovery["state"], "NEEDS_ORIGIN_REVIEW")
                        self.assertEqual(discovery["provider"], provider)
                        self.assertEqual(discovery["tenant"], tenant)
                    else:
                        self.assertEqual(discovery, {"status": "UNSUPPORTED_PROVIDER", "intent": None})
        with self.store.engine.connect() as connection:
            intents = connection.execute(select(m.verified_route_discovery_intents.c.provider)).scalars().all()
        self.assertEqual(sorted(intents), sorted(DISCOVERY_PROVIDERS))

    def test_approve_and_dismiss_replays_carry_the_same_outcome_field_as_first_response(self):
        path = ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")
        second = {"status": "RESOLVED_ATS_ROUTE",
                  "candidate_url": "https://boards.greenhouse.io/routesave/jobs/78",
                  "provider": "greenhouse", "tenant": "routesave"}
        with self.client() as client:
            with patch("apps.api.main.resolve_aggregator_redirect",
                       return_value=self.verified_ats_result()):
                saved = client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": "replay-approve-route"})
            self.assertEqual(saved.status_code, 201, saved.text)
            approve = f"/profiles/{self.profile['id']}/verified-route-discovery-intents/replay-approve-route/approve"
            first = client.post(approve, json={
                "expected_profile_version": self.profile_version, "revision": 1})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertIn("outcome", first.json())
            replay = client.post(approve, json={
                "expected_profile_version": self.profile_version, "revision": 1})
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertIn("outcome", replay.json())
            self.assertEqual(replay.json()["operation_id"], first.json()["operation_id"])
            self.assertEqual(replay.json()["outcome"]["status"], first.json()["outcome"]["status"])

            with patch("apps.api.main.resolve_aggregator_redirect", return_value=second):
                saved_second = client.post(path, json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": "replay-dismiss-route"})
            self.assertEqual(saved_second.status_code, 201, saved_second.text)
            dismiss = f"/profiles/{self.profile['id']}/verified-route-discovery-intents/replay-dismiss-route/dismiss"
            dismissed = client.post(dismiss, json={
                "expected_profile_version": self.profile_version, "revision": 1})
            self.assertEqual(dismissed.status_code, 200, dismissed.text)
            self.assertIn("outcome", dismissed.json())
            dismissed_replay = client.post(dismiss, json={
                "expected_profile_version": self.profile_version, "revision": 1})
            self.assertEqual(dismissed_replay.status_code, 200, dismissed_replay.text)
            self.assertEqual(dismissed_replay.json(), dismissed.json())


if __name__ == "__main__":
    unittest.main()
