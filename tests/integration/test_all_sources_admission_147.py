"""Synthetic #148 (MJ-REQ-147) all-sources resolution before admission."""
import unittest
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity
from tests.integration.all_sources_fixture_147 import (
    COMPANY_ID,
    DESTINATION_KEY,
    LEVER_REQUISITION,
    ROUTE_GH,
    ROUTE_GH_ALIAS,
    ROUTE_GH_DICE,
    ROUTE_GH_HIRING,
    ROUTE_LEVER,
    ROUTE_UNPROVEN,
    AllSourcesFixture147,
    block_outside_network,
)
from workers.tasks import execute_operation


class AllSourcesAdmission147Tests(AllSourcesFixture147):
    def test_four_source_listings_resolve_to_one_destination_before_admission(self):
        self.remove_routes(ROUTE_LEVER, ROUTE_UNPROVEN)
        aliases = {ROUTE_GH, ROUTE_GH_ALIAS, ROUTE_GH_DICE, ROUTE_GH_HIRING}
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            routes_response = client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            )
            self.assertEqual(routes_response.status_code, 200, routes_response.text)
            routes_body = routes_response.json()
            self.assertEqual(routes_body["distinct_count"], 1)
            self.assertEqual(len(routes_body["all_options"]), 1)
            option = routes_body["all_options"][0]
            self.assertEqual(
                {alias["id"] for alias in option["aliases"]}, aliases,
            )
            self.assertEqual(option["underlying_key"], DESTINATION_KEY)
            explanation = routes_body["destination_explanation"]
            self.assertEqual(explanation["destination_count"], 1)
            self.assertEqual(explanation["source_listing_count"], 4)
            self.assertEqual(explanation["unmatched_source_listing_count"], 0)
            self.assertEqual(len(explanation["destinations"][0]["route_ids"]), 4)
            self.assertIn(
                "4 source listing(s) resolved to 1 application destination",
                explanation["explanation"],
            )
            with self.store.engine.connect() as connection:
                self.assertEqual(
                    connection.execute(select(m.applications)).all(), [],
                )
                self.assertEqual(
                    connection.execute(select(m.operations)).all(), [],
                )

            payload = {
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "all-sources-admission-147-one",
                "expected_profile_version": self.profile_version,
                "route_mode": "ALL_DISTINCT",
            }
            admitted = client.post("/applications", json=payload)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            self.assertEqual(data["state"], "QUEUED")
            self.assertEqual(data["route_mode"], "ALL_DISTINCT")
            self.assertEqual(
                data["route_ids"], [option["preferred_route"]["id"]],
            )
            self.assertEqual(
                data["application_id"], identity(self.job_id, "fixture"),
            )
            self.assertEqual(data["application_channel_mode"], "NEW_PRIMARY")
            self.assertNotIn("application_ids", data)
            with self.store.engine.connect() as connection:
                operations = connection.execute(select(m.operations)).mappings().all()
            self.assertEqual(len(operations), 1)
            self.assertEqual(operations[0]["id"], data["operation_id"])
            self.assertEqual(operations[0]["kind"], "PREPARE")

            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)

            with self.store.engine.connect() as connection:
                applications = [
                    dict(row)
                    for row in connection.execute(select(m.applications)).mappings()
                ]
                choices = [
                    dict(row)
                    for row in connection.execute(
                        select(m.application_route_choices),
                    ).mappings()
                ]
                attempts = connection.execute(select(m.attempts)).all()
                documents = [
                    dict(row)
                    for row in connection.execute(select(m.documents)).mappings()
                ]
            self.assertEqual(len(applications), 1)
            self.assertEqual(applications[0]["id"], data["application_id"])
            self.assertEqual(applications[0]["route_id"], data["route_ids"][0])
            self.assertEqual(applications[0]["state"], "PREPARED")
            self.assertEqual(len(choices), 1)
            self.assertEqual(choices[0]["application_id"], data["application_id"])
            self.assertEqual(choices[0]["route_id"], data["route_ids"][0])
            self.assertEqual(choices[0]["underlying_key"], DESTINATION_KEY)
            self.assertEqual(choices[0]["requested_mode"], "ALL_DISTINCT")
            self.assertEqual(attempts, [])
            self.assertIn("resume", {row["kind"] for row in documents})

            detail = client.get(
                f"/profiles/fixture/applications/{data['application_id']}",
            )
            self.assertEqual(detail.status_code, 200, detail.text)
            application = detail.json()
            self.assertEqual(application["state"], "PREPARED")
            self.assertEqual(application["route_id"], data["route_ids"][0])
            self.assertIsNotNone(application["channel_identity"])
            self.assertEqual(len(application["route_choices"]), 1)
            route_explanation = application["route_explanation"]
            self.assertEqual(route_explanation["application_count"], 1)
            self.assertEqual(route_explanation["route_choice_count"], 1)
            self.assertEqual(route_explanation["requested_mode"], "ALL_DISTINCT")
            self.assertEqual(route_explanation["source_listing_count"], 4)
            self.assertEqual(
                route_explanation["selected_route_id"], data["route_ids"][0],
            )
            self.assertIn(
                "1 persisted route choice(s) in ALL_DISTINCT mode",
                route_explanation["explanation"],
            )

            replay = client.post("/applications", json=payload)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json()["operation_id"], data["operation_id"])
            self.assertEqual(
                replay.json()["application_id"], data["application_id"],
            )
            self.assertEqual(replay.json()["state"], "COMPLETED")
            self.assertEqual(self.store.count("applications"), 1)
            with self.store.engine.connect() as connection:
                self.assertEqual(
                    len(connection.execute(
                        select(m.application_route_choices),
                    ).all()),
                    1,
                )
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])

    def test_alias_groups_resolve_to_two_channels_before_fanout_admission(self):
        self.remove_routes(ROUTE_UNPROVEN)
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            routes_response = client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            )
            self.assertEqual(routes_response.status_code, 200, routes_response.text)
            routes_body = routes_response.json()
            self.assertEqual(routes_body["distinct_count"], 2)
            self.assertEqual(len(routes_body["all_options"]), 2)
            option_keys = {
                option["underlying_key"] for option in routes_body["all_options"]
            }
            preferred_ids = {
                option["preferred_route"]["id"]
                for option in routes_body["all_options"]
            }
            self.assertEqual(len(preferred_ids), 2)
            self.assertIn(ROUTE_LEVER, preferred_ids)
            self.assertIn(DESTINATION_KEY, option_keys)
            self.assertIn(
                f"ats:{COMPANY_ID}:lever:global:acme:{LEVER_REQUISITION}",
                option_keys,
            )

            admitted = client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "all-sources-admission-147-two",
                "expected_profile_version": self.profile_version,
                "route_mode": "ALL_DISTINCT",
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            self.assertEqual(data["route_mode"], "ALL_DISTINCT")
            self.assertEqual(set(data["route_ids"]), preferred_ids)
            self.assertEqual(len(data["route_ids"]), 2)
            self.assertEqual(len(data["application_ids"]), 2)
            self.assertEqual(len(set(data["application_ids"])), 2)
            self.assertEqual(data["application_id"], data["application_ids"][0])

            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)

            with self.store.engine.connect() as connection:
                applications = [
                    dict(row)
                    for row in connection.execute(select(m.applications)).mappings()
                ]
                choices = [
                    dict(row)
                    for row in connection.execute(
                        select(m.application_route_choices),
                    ).mappings()
                ]
                attempts = connection.execute(select(m.attempts)).all()
            self.assertEqual(len(applications), 2)
            self.assertEqual(
                {row["id"] for row in applications}, set(data["application_ids"]),
            )
            self.assertEqual({row["route_id"] for row in applications}, preferred_ids)
            self.assertEqual({row["state"] for row in applications}, {"PREPARED"})
            self.assertEqual(len(choices), 2)
            self.assertEqual(
                {row["application_id"] for row in choices},
                set(data["application_ids"]),
            )
            self.assertEqual({row["underlying_key"] for row in choices}, option_keys)
            self.assertEqual(
                {row["requested_mode"] for row in choices}, {"THIS_ROUTE"},
            )
            self.assertEqual(attempts, [])
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])


if __name__ == "__main__":
    unittest.main()
