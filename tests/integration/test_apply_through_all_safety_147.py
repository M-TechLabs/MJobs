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
        self.assertEqual(explanation["destination_count"], 1)
        self.assertEqual(explanation["source_listing_count"], 4)
        self.assertEqual(explanation["unmatched_source_listing_count"], 0)
        self.assertNotIn("application_count", explanation)
        self.assertNotIn("route_choice_count", explanation)
        self.assertNotIn("primary_destination_key", explanation)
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
        self.assertNotIn("route_choice_count", explanation["destinations"][0])
        self.assertNotIn("primary_for_application", explanation["destinations"][0])
        self.assertIn(
            "4 source listing(s) resolved to 1 application destination",
            explanation["explanation"],
        )
        self.assertIn(
            "preparation records one application bound to that destination",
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
        self.assertEqual(route_explanation["route_choice_count"], 1)
        self.assertEqual(route_explanation["requested_mode"], "ALL_DISTINCT")
        self.assertEqual(route_explanation["selected_route_id"], data["route_ids"][0])
        self.assertIs(route_explanation["selected_route_known"], True)
        self.assertEqual(
            route_explanation["primary_destination_key"],
            f"ats:{self.company_id}:greenhouse:acmetwo:123",
        )
        self.assertEqual(route_explanation["source_listing_count"], 4)
        self.assertIn("bound to the selected route", route_explanation["explanation"])
        self.assertIn(
            "1 persisted route choice(s) in ALL_DISTINCT mode",
            route_explanation["explanation"],
        )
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

    def test_two_destinations_explanation_matches_single_prepared_application(self):
        job_id = identity("apply-all-safety-147", "two-destinations")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": "multi-123",
                "title": "Multi Destination Engineer",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            for route_id, requisition, url in (
                ("route-primary-a", "opaque-a",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("route-secondary-b", "opaque-b",
                 "https://boards.greenhouse.io/acmetwo/jobs/124"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_id,
                    "company_id": self.company_id,
                    "provider": "greenhouse",
                    "tenant": "acmetwo",
                    "requisition": requisition,
                    "url": url,
                })
            for posting_id, source, url in (
                ("multi-listing-a", "dice",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("multi-listing-b", "hiringcafe",
                 "https://boards.greenhouse.io/acmetwo/jobs/124"),
            ):
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": job_id,
                    "source": source,
                    "source_job_id": f"{source}-multi",
                    "source_url": f"https://{source}.example.invalid/multi",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
        body = self.client.get(
            f"/jobs/{job_id}/routes?profile_id=fixture",
        ).json()
        self.assertEqual(body["distinct_count"], 2)
        explanation = body["destination_explanation"]
        primary_key = (
            f"ats:{self.company_id}:greenhouse:acmetwo:123"
        )
        secondary_key = (
            f"ats:{self.company_id}:greenhouse:acmetwo:124"
        )
        self.assertEqual(explanation["destination_count"], 2)
        self.assertNotIn("application_count", explanation)
        self.assertNotIn("route_choice_count", explanation)
        self.assertNotIn("primary_destination_key", explanation)
        self.assertIn(
            "one application bound to the selected route",
            explanation["explanation"],
        )
        self.assertIn(
            "one route choice per selected destination option",
            explanation["explanation"],
        )
        self.assertNotIn("first resolved destination", explanation["explanation"])
        self.assertNotIn("per destination", explanation["explanation"])

        admitted = self.client.post("/applications", json={
            "profile_id": "fixture",
            "job_id": job_id,
            "request_id": "apply-all-sources-147-two",
            "expected_profile_version": (
                self.store.profile("fixture")["version"]
            ),
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        data = admitted.json()
        self.assertEqual(len(data["route_ids"]), 2)
        with patch(
            "workers.tasks.apply_mock",
            side_effect=AssertionError("All Sources preparation must not submit"),
        ):
            result = execute_operation(data["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.connect() as connection:
            applications = connection.execute(
                select(m.applications).where(m.applications.c.job_id == job_id),
            ).mappings().all()
            choices = connection.execute(
                select(m.application_route_choices).where(
                    m.application_route_choices.c.application_id
                    == data["application_id"],
                ),
            ).mappings().all()
        self.assertEqual(len(applications), 1)
        primary_route_id = body["all_options"][0]["preferred_route"]["id"]
        self.assertEqual(applications[0]["route_id"], primary_route_id)
        self.assertEqual(
            {choice["underlying_key"] for choice in choices},
            {primary_key, secondary_key},
        )
        application = self.client.get(
            f"/profiles/fixture/applications/{data['application_id']}",
        )
        self.assertEqual(application.status_code, 200, application.text)
        readback = application.json()["route_explanation"]
        self.assertEqual(readback["application_count"], 1)
        self.assertEqual(readback["route_choice_count"], 2)
        self.assertEqual(readback["requested_mode"], "ALL_DISTINCT")
        self.assertEqual(readback["selected_route_id"], primary_route_id)
        self.assertIs(readback["selected_route_known"], True)
        self.assertEqual(readback["primary_destination_key"], primary_key)
        self.assertEqual(
            [
                item["destination_key"] for item in readback["destinations"]
                if item.get("selected_for_application")
            ],
            [primary_key],
        )
        self.assertEqual(
            [
                item["destination_key"] for item in readback["destinations"]
                if item.get("primary_for_application")
            ],
            [primary_key],
        )
        self.assertIn("bound to the selected route", readback["explanation"])
        self.assertIn("greenhouse · acmetwo · 123", readback["explanation"])
        self.assertIn(
            "2 persisted route choice(s) in ALL_DISTINCT mode",
            readback["explanation"],
        )
        self.assertNotIn("first resolved destination", readback["explanation"])

    def test_unrelated_posting_stays_unmatched_through_route_api(self):
        job_id = identity("apply-all-safety-147", "unmatched-posting")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": "single-123",
                "title": "Single Destination Engineer",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-single",
                "job_id": job_id,
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant": "acmetwo",
                "requisition": "opaque-single",
                "url": "https://boards.greenhouse.io/acmetwo/jobs/555",
            })
            upsert(connection, m.postings, {
                "id": "posting-unrelated",
                "job_id": job_id,
                "source": "unrelated-board",
                "source_job_id": "unrelated-555",
                "source_url": "https://unrelated.example.invalid/555",
                "application_url": "https://unrelated.example.invalid/apply/999",
                "raw": {"source": "unrelated-board", "synthetic": True},
                "fetched_at": "2026-12-20T12:00:00Z",
            })
        response = self.client.get(
            f"/jobs/{job_id}/routes?profile_id=fixture",
        )
        self.assertEqual(response.status_code, 200, response.text)
        explanation = response.json()["destination_explanation"]
        self.assertEqual(explanation["destination_count"], 1)
        self.assertNotIn("application_count", explanation)
        self.assertEqual(explanation["unmatched_source_listing_count"], 1)
        self.assertEqual(
            explanation["destinations"][0]["source_listing_count"], 0,
        )
        listing = explanation["source_listings"][0]
        self.assertIsNone(listing["destination_key"])
        self.assertEqual(listing["reason"], "UNMATCHED_SOURCE_RECORD")
        self.assertIn(
            "could not be matched to a saved route",
            explanation["explanation"],
        )

    def test_workday_canonical_identity_includes_cluster_through_api(self):
        job_id = identity("apply-all-safety-147", "workday-clusters")
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_ats_tenants, {
                "id": "tenant-workday-147",
                "company_id": self.company_id,
                "provider": "workday",
                "tenant_identifier": "acmewd",
                "organization_identifier": "acmewd",
                "board_identifier": "acmewd",
                "confidence": 0.96,
                "evidence": ["PUBLIC_API_BOARD"],
                "first_seen_at": "2026-12-01T00:00:00Z",
                "last_seen_at": "2026-12-01T00:00:00Z",
            })
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": "R123",
                "title": "Workday Cluster Engineer",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-wd1",
                "job_id": job_id,
                "company_id": self.company_id,
                "provider": "workday",
                "tenant": "acmewd",
                "requisition": "R123",
                "url": (
                    "https://acmewd.wd1.myworkdayjobs.com/en-US/"
                    "careers/job/Platform-Engineer_R123"
                ),
            })
        response = self.client.get(
            f"/jobs/{job_id}/routes?profile_id=fixture",
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["distinct_count"], 1)
        self.assertEqual(
            {option["underlying_key"] for option in body["all_options"]},
            {
                f"ats:{self.company_id}:workday:acmewd:r123:acmewd.wd1.myworkdayjobs.com",
            },
        )
        hosts = {
            alias["canonical_ats_identity"]["host"]
            for option in body["all_options"]
            for alias in option["aliases"]
        }
        self.assertEqual(hosts, {"acmewd.wd1.myworkdayjobs.com"})
        self.assertEqual(
            body["destination_explanation"]["destination_count"], 1,
        )
        self.assertIn(
            "(acmewd.wd1.myworkdayjobs.com)",
            body["destination_explanation"]["destinations"][0]["destination"]["label"],
        )

    def _create_two_destination_job(self, suffix):
        job_id = identity("apply-all-safety-147", suffix)
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": f"req-{suffix}",
                "title": f"Mode Engineer {suffix}",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            for route_id, requisition, url in (
                ("route-probeeng", "opaque-122",
                 "https://boards.greenhouse.io/acmetwo/jobs/122"),
                ("route-ops", "opaque-223",
                 "https://boards.greenhouse.io/acmetwo/jobs/223"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_id,
                    "company_id": self.company_id,
                    "provider": "greenhouse",
                    "tenant": "acmetwo",
                    "requisition": requisition,
                    "url": url,
                })
            for posting_id, source, url in (
                ("posting-probeeng", "dice",
                 "https://boards.greenhouse.io/acmetwo/jobs/122"),
                ("posting-ops", "hiringcafe",
                 "https://boards.greenhouse.io/acmetwo/jobs/223"),
            ):
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": job_id,
                    "source": source,
                    "source_job_id": f"{source}-{suffix}",
                    "source_url": f"https://{source}.example.invalid/{suffix}",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
        return job_id

    def _prepare_in_mode(self, job_id, route_mode, request_id, route_id=None):
        payload = {
            "profile_id": "fixture",
            "job_id": job_id,
            "request_id": request_id,
            "expected_profile_version": (
                self.store.profile("fixture")["version"]
            ),
            "route_mode": route_mode,
        }
        if route_id is not None:
            payload["route_id"] = route_id
        admitted = self.client.post("/applications", json=payload)
        self.assertEqual(admitted.status_code, 202, admitted.text)
        data = admitted.json()
        with patch(
            "workers.tasks.apply_mock",
            side_effect=AssertionError("Route preparation must not submit"),
        ):
            result = execute_operation(data["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        application = self.client.get(
            f"/profiles/fixture/applications/{data['application_id']}",
        )
        self.assertEqual(application.status_code, 200, application.text)
        return data, application.json()

    def test_this_route_application_explanation_derives_from_persisted_choice(self):
        job_id = self._create_two_destination_job("this-route-mode")
        routes_body = self.client.get(
            f"/jobs/{job_id}/routes?profile_id=fixture",
        ).json()
        self.assertNotIn(
            "primary_destination_key", routes_body["destination_explanation"],
        )
        probeeng_key = (
            f"ats:{self.company_id}:greenhouse:acmetwo:122"
        )
        ops_key = (
            f"ats:{self.company_id}:greenhouse:acmetwo:223"
        )
        admitted, application = self._prepare_in_mode(
            job_id, "THIS_ROUTE", "apply-all-147-this-route",
            route_id="route-ops",
        )
        self.assertEqual(admitted["route_ids"], ["route-ops"])
        self.assertEqual(application["route_id"], "route-ops")
        explanation = application["route_explanation"]
        self.assertEqual(explanation["application_count"], 1)
        self.assertEqual(explanation["route_choice_count"], 1)
        self.assertEqual(explanation["requested_mode"], "THIS_ROUTE")
        self.assertEqual(explanation["requested_modes"], ["THIS_ROUTE"])
        self.assertEqual(explanation["selected_route_id"], "route-ops")
        self.assertIs(explanation["selected_route_known"], True)
        self.assertEqual(explanation["primary_destination_key"], ops_key)
        self.assertEqual(len(explanation["route_choices"]), 1)
        self.assertEqual(explanation["route_choices"][0]["route_id"], "route-ops")
        by_key = {
            item["destination_key"]: item
            for item in explanation["destinations"]
        }
        self.assertIs(by_key[probeeng_key]["primary_for_application"], False)
        self.assertIs(by_key[probeeng_key]["selected_for_application"], False)
        self.assertEqual(
            by_key[probeeng_key]["persisted_route_choice_count"], 0,
        )
        self.assertIs(by_key[ops_key]["primary_for_application"], True)
        self.assertIs(by_key[ops_key]["selected_for_application"], True)
        self.assertEqual(by_key[ops_key]["persisted_route_choice_count"], 1)
        self.assertIn("bound to the selected route", explanation["explanation"])
        self.assertIn("greenhouse · acmetwo · 223", explanation["explanation"])
        self.assertIn(
            "1 persisted route choice(s) in THIS_ROUTE mode",
            explanation["explanation"],
        )
        self.assertNotIn("first resolved destination", explanation["explanation"])

    def test_default_mode_explanation_matches_largest_key_selected_route(self):
        job_id = self._create_two_destination_job("default-mode")
        probeeng_key = (
            f"ats:{self.company_id}:greenhouse:acmetwo:122"
        )
        ops_key = (
            f"ats:{self.company_id}:greenhouse:acmetwo:223"
        )
        admitted, application = self._prepare_in_mode(
            job_id, "DEFAULT", "apply-all-147-default",
        )
        self.assertEqual(admitted["route_ids"], ["route-ops"])
        self.assertEqual(application["route_id"], "route-ops")
        explanation = application["route_explanation"]
        self.assertEqual(explanation["application_count"], 1)
        self.assertEqual(explanation["route_choice_count"], 1)
        self.assertEqual(explanation["requested_mode"], "DEFAULT")
        self.assertEqual(explanation["selected_route_id"], "route-ops")
        self.assertIs(explanation["selected_route_known"], True)
        self.assertEqual(explanation["primary_destination_key"], ops_key)
        by_key = {
            item["destination_key"]: item
            for item in explanation["destinations"]
        }
        self.assertIs(by_key[probeeng_key]["primary_for_application"], False)
        self.assertIs(by_key[probeeng_key]["selected_for_application"], False)
        self.assertEqual(
            by_key[probeeng_key]["persisted_route_choice_count"], 0,
        )
        self.assertIs(by_key[ops_key]["primary_for_application"], True)
        self.assertIs(by_key[ops_key]["selected_for_application"], True)
        self.assertEqual(by_key[ops_key]["persisted_route_choice_count"], 1)
        self.assertIn("bound to the selected route", explanation["explanation"])
        self.assertIn("greenhouse · acmetwo · 223", explanation["explanation"])
        self.assertIn(
            "1 persisted route choice(s) in DEFAULT mode",
            explanation["explanation"],
        )
        self.assertNotIn("first resolved destination", explanation["explanation"])


if __name__ == "__main__":
    unittest.main()
