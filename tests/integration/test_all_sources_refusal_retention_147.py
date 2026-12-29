"""Synthetic #148: an ambiguous all-sources request preserves prior history."""
from unittest.mock import patch

from packages.persistence import models as m
from packages.persistence.store import identity, upsert
from tests.integration.all_sources_fixture_147 import (
    COMPANY_ID,
    DESTINATION_KEY,
    ROUTE_GH,
    ROUTE_GH_ALIAS,
    ROUTE_GH_DICE,
    ROUTE_GH_HIRING,
    AllSourcesFixture147,
    block_outside_network,
)


class TestAllSourcesRefusalRetention(AllSourcesFixture147):
    def test_unproven_destination_refuses_without_altering_record_or_queuing_work(self):
        application_id = identity(self.job_id, "fixture")
        with self.store.engine.begin() as connection:
            upsert(connection, m.applications, {
                "id": application_id, "job_id": self.job_id,
                "route_id": ROUTE_GH, "profile_id": "fixture",
                "profile_version": self.profile_version,
                "state": "CONFIRMED", "target": "MOCK", "fact_ids": [],
                "trace": [], "document_version": 1,
                "confirmation": "synthetic-confirmation",
                "created_at": "2026-12-01T12:00:00Z",
                "submitted_at": "2026-12-01T12:01:00Z",
            })
            upsert(connection, m.application_route_choices, {
                "id": identity(
                    "application-route-choice", application_id, DESTINATION_KEY,
                ),
                "application_id": application_id,
                "route_id": ROUTE_GH,
                "underlying_key": DESTINATION_KEY,
                "requested_mode": "ALL_DISTINCT",
                "state": "PLANNED",
                "created_at": "2026-12-01T11:59:00Z",
            })
        with block_outside_network() as blocked:
            with patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError(
                    "Refused All Sources admission must not submit",
                ),
            ) as apply_mock:
                with self.client() as client:
                    routes_response = client.get(
                        f"/jobs/{self.job_id}/routes",
                        params={"profile_id": "fixture"},
                    )
                    self.assertEqual(
                        routes_response.status_code, 200, routes_response.text,
                    )
                    routes_body = routes_response.json()
                    self.assertEqual(routes_body["distinct_count"], 3)
                    options = {
                        option["underlying_key"]: option
                        for option in routes_body["all_options"]
                    }
                    self.assertEqual(
                        {
                            alias["id"]
                            for alias in options[DESTINATION_KEY]["aliases"]
                        },
                        {
                            ROUTE_GH, ROUTE_GH_ALIAS, ROUTE_GH_DICE,
                            ROUTE_GH_HIRING,
                        },
                    )
                    self.assertIn(
                        f"employer:{COMPANY_ID}:other-1", options,
                    )
                    self.assertIn(
                        f"ats:{COMPANY_ID}:lever:global:acme:"
                        "123e4567-e89b-12d3-a456-426614174000",
                        options,
                    )
                    explanation = routes_body["destination_explanation"]
                    self.assertEqual(explanation["destination_count"], 3)
                    self.assertEqual(explanation["source_listing_count"], 4)
                    self.assertEqual(
                        explanation["unmatched_source_listing_count"], 0,
                    )

                    before = self.snapshot()
                    self.assertEqual(
                        [row["id"] for row in before["applications"]],
                        [application_id],
                    )
                    self.assertEqual(
                        before["applications"][0]["state"], "CONFIRMED",
                    )
                    self.assertEqual(
                        before["applications"][0]["route_id"], ROUTE_GH,
                    )
                    self.assertEqual(
                        len(before["application_route_choices"]), 1,
                    )
                    self.assertEqual(before["operations"], [])
                    self.assertEqual(before["attempts"], [])
                    self.assertEqual(before["documents"], [])

                    response = client.post("/applications", json={
                        "profile_id": "fixture", "job_id": self.job_id,
                        "request_id": "all-sources-unproven-record-retention-148",
                        "route_mode": "ALL_DISTINCT",
                    })
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(
                        response.json()["detail"],
                        "APPLICATION_CHANNEL_EVIDENCE_REQUIRED",
                    )
                    readback = client.get(
                        f"/profiles/fixture/applications/{application_id}",
                    )
                    self.assertEqual(readback.status_code, 200, readback.text)
                    self.assertEqual(readback.json()["state"], "CONFIRMED")
                    self.assertEqual(readback.json()["route_id"], ROUTE_GH)
                    settings = client.get("/settings")
                    self.assertEqual(settings.status_code, 200, settings.text)
                    self.assertIs(
                        settings.json()["external_submission_enabled"], False,
                    )
                self.assertFalse(apply_mock.called)
            self.assertEqual(blocked, [])
        self.assertEqual(self.snapshot(), before)
