"""Synthetic API/SQLite proof for MJ-REQ-147 single-destination preparation."""

import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class ApplyThroughAllSafety147IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-apply-all-safety-147-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = "http://127.0.0.1:1"
        self.store = Store(
            f"sqlite:///{(self.root / 'routes-147.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.job_id = identity("apply-all-safety-147", "job")
        self.company_id = "company-apply-all-147"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id,
                "name": "Synthetic Apply All Employer",
                "domain": "apply-all.example.invalid",
            })
            upsert(connection, m.company_ats_tenants, {
                "id": "tenant-apply-all-147",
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
            upsert(connection, m.jobs, {
                "id": self.job_id,
                "company_id": self.company_id,
                "requisition": "123",
                "title": "Platform Engineer",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            routes = [
                ("route-dice", "dice-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice"),
                ("route-hiring", "hiring-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiring"),
                ("route-remote", "remote-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("route-company", "company-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123"),
            ]
            for route_id, requisition, url in routes:
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": self.job_id,
                    "company_id": self.company_id,
                    "provider": "greenhouse",
                    "tenant": "acmetwo",
                    "requisition": requisition,
                    "url": url,
                })
            postings = [
                ("listing-dice", "dice", "dice-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("listing-hiring", "hiringcafe", "hiring-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?utm_source=hiring"),
                ("listing-remote", "remoterocket", "remote-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("listing-company", "company-page", "company-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123"),
            ]
            for posting_id, source, source_job_id, url in postings:
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": self.job_id,
                    "source": source,
                    "source_job_id": source_job_id,
                    "source_url": f"https://{source}.example.invalid/{source_job_id}",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def test_routes_explain_and_prepare_one_application_for_four_listings(self):
        response = self.client.get(
            f"/jobs/{self.job_id}/routes?profile_id=fixture",
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["distinct_count"], 1)
        self.assertEqual(len(body["all_options"]), 1)
        self.assertEqual(
            {alias["id"] for alias in body["all_options"][0]["aliases"]},
            {"route-dice", "route-hiring", "route-remote", "route-company"},
        )
        self.assertEqual(
            body["all_options"][0]["underlying_key"],
            f"ats:{self.company_id}:greenhouse:acmetwo:123",
        )
        explanation = body["destination_explanation"]
        self.assertEqual(explanation["application_count"], 1)
        self.assertEqual(explanation["source_listing_count"], 4)
        self.assertEqual(explanation["unmatched_source_listing_count"], 0)
        self.assertEqual(
            explanation["destinations"][0]["destination"]["kind"],
            "VERIFIED_ATS",
        )
        self.assertEqual(
            explanation["destinations"][0]["destination"]["requisition"],
            "123",
        )
        self.assertEqual(
            explanation["destinations"][0]["route_ids"],
            ["route-company", "route-dice", "route-hiring", "route-remote"],
        )
        self.assertIn(
            "4 source listing(s) resolved to 1 application destination",
            explanation["explanation"],
        )
        self.assertEqual(len(body["source_records"]), 4)

        admitted = self.client.post("/applications", json={
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": "apply-all-sources-147",
            "expected_profile_version": (
                self.store.profile("fixture")["version"]
            ),
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        data = admitted.json()
        self.assertEqual(len(data["route_ids"]), 1)
        self.assertEqual(data["application_id"], identity(self.job_id, "fixture"))
        operation_id = data["operation_id"]
        with patch(
            "workers.tasks.apply_mock",
            side_effect=AssertionError("All Sources preparation must not submit"),
        ):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        application = self.client.get(
            f"/profiles/fixture/applications/{data['application_id']}",
        )
        self.assertEqual(application.status_code, 200, application.text)
        application_body = application.json()
        self.assertEqual(application_body["state"], "PREPARED")
        self.assertEqual(application_body["route_id"], data["route_ids"][0])
        self.assertEqual(len(application_body["route_choices"]), 1)
        self.assertEqual(
            application_body["route_choices"][0]["underlying_key"],
            f"ats:{self.company_id}:greenhouse:acmetwo:123",
        )
        route_explanation = application_body["route_explanation"]
        self.assertEqual(route_explanation["application_count"], 1)
        self.assertEqual(route_explanation["source_listing_count"], 4)
        selected_destinations = [
            item for item in route_explanation["destinations"]
            if item.get("selected_for_application")
        ]
        self.assertEqual(len(selected_destinations), 1)
        self.assertEqual(
            selected_destinations[0]["destination_key"],
            f"ats:{self.company_id}:greenhouse:acmetwo:123",
        )
        with self.store.engine.connect() as connection:
            applications = connection.execute(
                select(m.applications),
            ).mappings().all()
            choices = connection.execute(
                select(m.application_route_choices),
            ).mappings().all()
            attempts = connection.execute(
                select(m.attempts),
            ).mappings().all()
        self.assertEqual(len(applications), 1)
        self.assertEqual(applications[0]["route_id"], data["route_ids"][0])
        self.assertEqual(len(choices), 1)
        self.assertEqual(choices[0]["requested_mode"], "ALL_DISTINCT")
        self.assertEqual(len(attempts), 0)
        settings = self.client.get("/settings")
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertIs(settings.json()["external_submission_enabled"], False)


if __name__ == "__main__":
    unittest.main()
