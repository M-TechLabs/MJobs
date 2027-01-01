"""Synthetic #148 (MJ-REQ-147) all-sources resolution before admission."""
import hashlib
import unittest
from copy import deepcopy
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_name_confirmation
from services.dedupe.routes import canonical_destination_key, route_underlying_key
from tests.integration.all_sources_fixture_147 import (
    COMPANY_ID,
    COMPANY_NAME,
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

    def test_verified_employer_canonical_url_aliases_resolve_to_one_destination(self):
        self.remove_routes(
            ROUTE_GH, ROUTE_GH_ALIAS, ROUTE_GH_DICE, ROUTE_GH_HIRING,
            ROUTE_LEVER, ROUTE_UNPROVEN,
        )
        employer_routes = {
            "route-employer-a": (
                "redirect-" + "a" * 48,
                "https://careers.acme.test/jobs/424242",
            ),
            "route-employer-b": (
                "opaque-employer-b",
                "https://Careers.Acme.Test/jobs//424242/?utm_source=dice",
            ),
        }
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.postings))
            for route_id, (requisition, url) in employer_routes.items():
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": self.job_id,
                    "company_id": COMPANY_ID,
                    "provider": "employer",
                    "tenant": "",
                    "requisition": requisition,
                    "url": url,
                })
            for posting_id, source, url in (
                (
                    "listing-employer-a",
                    "company-page",
                    "https://careers.acme.test/jobs/424242",
                ),
                (
                    "listing-employer-b",
                    "dice",
                    "https://careers.acme.test/jobs/424242?utm_source=dice",
                ),
            ):
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": self.job_id,
                    "source": source,
                    "source_job_id": f"{source}-424242",
                    "source_url": f"https://{source}.example.invalid/424242",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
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
            self.assertEqual(
                routes_response.status_code, 200, routes_response.text,
            )
            routes_body = routes_response.json()
            self.assertEqual(routes_body["distinct_count"], 1)
            self.assertEqual(len(routes_body["all_options"]), 1)
            option = routes_body["all_options"][0]
            self.assertEqual(
                {alias["id"] for alias in option["aliases"]},
                set(employer_routes),
            )
            preferred_id = option["preferred_route"]["id"]
            self.assertEqual(preferred_id, "route-employer-b")
            self.assertEqual(
                option["underlying_key"],
                canonical_destination_key(option["preferred_route"]),
            )
            explanation = routes_body["destination_explanation"]
            self.assertEqual(explanation["destination_count"], 1)
            self.assertEqual(explanation["source_listing_count"], 2)
            self.assertEqual(explanation["unmatched_source_listing_count"], 0)
            self.assertEqual(
                explanation["destinations"][0]["route_ids"],
                sorted(employer_routes),
            )
            self.assertEqual(
                explanation["destinations"][0]["source_posting_ids"],
                ["listing-employer-a", "listing-employer-b"],
            )

            admitted = client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "all-sources-employer-alias-147",
                "expected_profile_version": self.profile_version,
                "route_mode": "ALL_DISTINCT",
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            self.assertEqual(data["route_ids"], [preferred_id])
            self.assertEqual(data["application_channel_mode"], "NEW_PRIMARY")
            self.assertNotIn("application_ids", data)
            self.assertEqual(
                data["application_id"], identity(self.job_id, "fixture"),
            )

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
            self.assertEqual(applications[0]["route_id"], preferred_id)
            self.assertEqual(applications[0]["state"], "PREPARED")
            self.assertEqual(len(choices), 1)
            self.assertEqual(choices[0]["route_id"], preferred_id)
            self.assertEqual(
                choices[0]["underlying_key"], option["underlying_key"],
            )
            self.assertEqual(choices[0]["requested_mode"], "ALL_DISTINCT")
            self.assertEqual(attempts, [])
            self.assertIn("resume", {row["kind"] for row in documents})
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])

    def _prepare_gh_alias_application(self, client, request_id):
        admitted = client.post("/applications", json={
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": request_id,
            "expected_profile_version": self.profile_version,
            "route_mode": "THIS_ROUTE",
            "route_id": ROUTE_GH,
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        data = admitted.json()
        self.assertEqual(data["route_ids"], [ROUTE_GH])
        completed = execute_operation(data["operation_id"])
        self.assertEqual(completed["status"], "COMPLETED", completed)
        return data["application_id"]

    def _channel_rows(self, application_id, store=None):
        with (store or self.store).engine.connect() as connection:
            application = dict(connection.execute(
                select(m.applications).where(
                    m.applications.c.id == application_id,
                ),
            ).mappings().one())
            choices = [
                dict(row)
                for row in connection.execute(
                    select(m.application_route_choices).where(
                        m.application_route_choices.c.application_id
                        == application_id,
                    ).order_by(m.application_route_choices.c.id),
                ).mappings()
            ]
            documents = [
                dict(row)
                for row in connection.execute(
                    select(m.documents).where(
                        m.documents.c.application_id == application_id,
                    ).order_by(m.documents.c.id),
                ).mappings()
            ]
        return application, choices, documents

    def test_all_distinct_reuses_prepared_route_alias_without_regenerating(self):
        self.remove_routes(ROUTE_LEVER, ROUTE_UNPROVEN)
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            existing_id = self._prepare_gh_alias_application(
                client, "all-sources-alias-prepared-first",
            )
            before = self._channel_rows(existing_id)
            application, choices, documents = before
            self.assertEqual(application["route_id"], ROUTE_GH)
            self.assertEqual(application["state"], "PREPARED")
            self.assertEqual(application["document_version"], 1)
            self.assertEqual(len(choices), 1)
            self.assertEqual(choices[0]["route_id"], ROUTE_GH)
            self.assertIn("resume", {row["kind"] for row in documents})

            admitted = client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "all-sources-alias-prepared-all",
                "expected_profile_version": self.profile_version,
                "route_mode": "ALL_DISTINCT",
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            self.assertEqual(data["application_channel_mode"], "SAME_CHANNEL")
            self.assertEqual(data["application_id"], existing_id)
            self.assertNotIn("application_ids", data)
            self.assertEqual(data["route_ids"], [ROUTE_GH_HIRING])

            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            self.assertEqual(self._channel_rows(existing_id), before)
            self.assertEqual(self.store.count("applications"), 1)
            self.assertEqual(self.store.count("documents"), len(documents))
            with self.store.engine.connect() as connection:
                attempts = connection.execute(select(m.attempts)).all()
            self.assertEqual(attempts, [])
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])

    def test_all_distinct_reuses_confirmed_alias_application_and_other_channel(self):
        self.remove_routes(ROUTE_UNPROVEN)
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            existing_id = self._prepare_gh_alias_application(
                client, "all-sources-confirmed-alias-first",
            )
            with self.store.engine.begin() as connection:
                connection.execute(
                    m.applications.update()
                    .where(m.applications.c.id == existing_id)
                    .values(
                        state="CONFIRMED",
                        confirmation="synthetic-confirmation",
                        submitted_at="2026-12-01T12:01:00Z",
                    ),
                )
            before = self._channel_rows(existing_id)
            self.assertEqual(before[0]["state"], "CONFIRMED")
            self.assertEqual(before[0]["route_id"], ROUTE_GH)

            admitted = client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "all-sources-confirmed-alias-all",
                "expected_profile_version": self.profile_version,
                "route_mode": "ALL_DISTINCT",
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            self.assertEqual(data["application_channel_mode"], "SAME_CHANNEL")
            self.assertEqual(data["application_ids"][0], existing_id)
            self.assertEqual(len(data["application_ids"]), 2)
            self.assertEqual(
                set(data["route_ids"]),
                {ROUTE_GH_HIRING, ROUTE_LEVER},
            )

            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            self.assertEqual(self._channel_rows(existing_id), before)
            new_application_id = data["application_ids"][1]
            new_application, new_choices, new_documents = self._channel_rows(
                new_application_id,
            )
            self.assertEqual(new_application["route_id"], ROUTE_LEVER)
            self.assertEqual(new_application["state"], "PREPARED")
            self.assertEqual(new_application["document_version"], 1)
            self.assertEqual(len(new_choices), 1)
            self.assertEqual(new_choices[0]["route_id"], ROUTE_LEVER)
            self.assertIn("resume", {row["kind"] for row in new_documents})
            with self.store.engine.connect() as connection:
                attempts = connection.execute(select(m.attempts)).all()
            self.assertEqual(attempts, [])
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])

    def _replace_routes_with_employer_aliases(self, routes, postings):
        self.remove_routes(
            ROUTE_GH, ROUTE_GH_ALIAS, ROUTE_GH_DICE, ROUTE_GH_HIRING,
            ROUTE_LEVER, ROUTE_UNPROVEN,
        )
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.postings))
            for route_id, requisition, url in routes:
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": self.job_id,
                    "company_id": COMPANY_ID,
                    "provider": "employer",
                    "tenant": "",
                    "requisition": requisition,
                    "url": url,
                })
            for posting_id, source, url in postings:
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": self.job_id,
                    "source": source,
                    "source_job_id": f"{source}-424242",
                    "source_url": f"https://{source}.example.invalid/424242",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })

    def test_employer_alias_canonical_identity_is_retained_across_retry_and_reopen(self):
        canonical_url = "https://careers.acme.test/jobs/424242"
        self._replace_routes_with_employer_aliases(
            (
                ("route-employer-a", "opaque-employer-a", canonical_url),
                (
                    "route-employer-b",
                    "opaque-employer-b",
                    "https://Careers.Acme.Test/jobs//424242/?utm_source=dice",
                ),
            ),
            (("listing-employer", "company-page", canonical_url),),
        )
        payload = {
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": "employer-alias-retry-reopen-1",
            "expected_profile_version": self.profile_version,
            "route_mode": "ALL_DISTINCT",
        }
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
            self.assertEqual(
                routes_response.status_code, 200, routes_response.text,
            )
            routes_body = routes_response.json()
            self.assertEqual(routes_body["distinct_count"], 1)
            option = routes_body["all_options"][0]
            canonical_key = canonical_destination_key(option["preferred_route"])
            self.assertEqual(option["underlying_key"], canonical_key)
            self.assertEqual(
                routes_body["destination_explanation"]["destinations"][0][
                    "destination_key"
                ],
                canonical_key,
            )
            admitted = client.post("/applications", json=payload)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            readback = client.get(
                f"/profiles/fixture/applications/{data['application_id']}",
            )
            self.assertEqual(readback.status_code, 200, readback.text)
            application = readback.json()
            self.assertEqual(
                [choice["underlying_key"] for choice in application["route_choices"]],
                [canonical_key],
            )
            self.assertEqual(
                application["route_explanation"]["primary_destination_key"],
                canonical_key,
            )
            self.assertIs(
                application["route_explanation"]["selected_route_known"], True,
            )
            before = self._channel_rows(data["application_id"])
            self.assertEqual(blocked, [])

        self.store.engine.dispose()
        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            TestClient(create_app(
                reopened, self.origin, self.root, operation_mode="FIXTURE",
            )) as client,
        ):
            replay = client.post("/applications", json=payload)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json()["operation_id"], data["operation_id"])
            self.assertEqual(replay.json()["state"], "COMPLETED")
            retried = client.post("/applications", json={
                **payload, "request_id": "employer-alias-retry-reopen-2",
            })
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(
                retried.json()["application_channel_mode"], "SAME_CHANNEL",
            )
            self.assertEqual(
                retried.json()["application_id"], data["application_id"],
            )
            completed = execute_operation(retried.json()["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            self.assertEqual(
                self._channel_rows(data["application_id"], store=reopened),
                before,
            )
            readback = client.get(
                f"/profiles/fixture/applications/{data['application_id']}",
            )
            self.assertEqual(readback.status_code, 200, readback.text)
            application = readback.json()
            self.assertEqual(
                [choice["underlying_key"] for choice in application["route_choices"]],
                [canonical_key],
            )
            self.assertEqual(
                application["route_explanation"]["primary_destination_key"],
                canonical_key,
            )
            self.assertEqual(
                application["route_explanation"]["route_choice_count"], 1,
            )
            self.assertEqual(blocked, [])
        self.assertEqual(reopened.count("applications"), 1)
        self.assertEqual(reopened.count("application_route_choices"), 1)

    def test_employer_alias_added_after_reopen_retains_canonical_route_choice(self):
        canonical_url = "https://careers.acme.test/jobs/424242"
        self._replace_routes_with_employer_aliases(
            (("route-employer-a", "opaque-employer-a", canonical_url),),
            (("listing-employer", "company-page", canonical_url),),
        )
        payload = {
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": "employer-alias-added-retry-reopen-1",
            "expected_profile_version": self.profile_version,
            "route_mode": "ALL_DISTINCT",
        }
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
            self.assertEqual(
                routes_response.status_code, 200, routes_response.text,
            )
            option = routes_response.json()["all_options"][0]
            canonical_key = canonical_destination_key(option["preferred_route"])
            self.assertEqual(option["underlying_key"], canonical_key)
            admitted = client.post("/applications", json=payload)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            before = self._channel_rows(data["application_id"])
            self.assertEqual(
                [choice["underlying_key"] for choice in before[1]],
                [canonical_key],
            )
            self.assertEqual(blocked, [])

        self.store.engine.dispose()
        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        with reopened.engine.begin() as connection:
            upsert(connection, m.routes, {
                "id": "route-employer-b",
                "job_id": self.job_id,
                "company_id": COMPANY_ID,
                "provider": "employer",
                "tenant": "",
                "requisition": "opaque-employer-b",
                "url": "https://Careers.Acme.Test/jobs//424242/?utm_source=dice",
            })
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            TestClient(create_app(
                reopened, self.origin, self.root, operation_mode="FIXTURE",
            )) as client,
        ):
            routes_response = client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            )
            self.assertEqual(
                routes_response.status_code, 200, routes_response.text,
            )
            routes_body = routes_response.json()
            self.assertEqual(routes_body["distinct_count"], 1)
            self.assertEqual(
                routes_body["all_options"][0]["underlying_key"], canonical_key,
            )
            retried = client.post("/applications", json={
                **payload, "request_id": "employer-alias-added-retry-reopen-2",
            })
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(
                retried.json()["application_channel_mode"], "SAME_CHANNEL",
            )
            completed = execute_operation(retried.json()["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            self.assertEqual(
                self._channel_rows(data["application_id"], store=reopened),
                before,
            )
            readback = client.get(
                f"/profiles/fixture/applications/{data['application_id']}",
            )
            self.assertEqual(readback.status_code, 200, readback.text)
            explanation = readback.json()["route_explanation"]
            self.assertEqual(explanation["route_choice_count"], 1)
            self.assertEqual(
                explanation["primary_destination_key"], canonical_key,
            )
            self.assertIs(explanation["selected_route_known"], True)
            self.assertEqual(blocked, [])
        self.assertEqual(reopened.count("applications"), 1)
        self.assertEqual(reopened.count("application_route_choices"), 1)

    def _set_legacy_confirmed_route_choice(self, application_id, legacy_key):
        with self.store.engine.begin() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    select(m.application_route_choices).where(
                        m.application_route_choices.c.application_id
                        == application_id,
                    ),
                ).mappings()
            ]
            self.assertEqual(len(rows), 1)
            original = rows[0]
            connection.execute(
                delete(m.application_route_choices).where(
                    m.application_route_choices.c.application_id
                    == application_id,
                ),
            )
            upsert(connection, m.application_route_choices, {
                "id": identity(
                    "application-route-choice", application_id, legacy_key,
                ),
                "application_id": application_id,
                "route_id": original["route_id"],
                "underlying_key": legacy_key,
                "requested_mode": original["requested_mode"],
                "state": original["state"],
                "created_at": "2026-12-01T12:00:00Z",
            })
            connection.execute(
                m.applications.update()
                .where(m.applications.c.id == application_id)
                .values(
                    state="CONFIRMED",
                    confirmation="synthetic-confirmation",
                    submitted_at="2026-12-01T12:01:00Z",
                ),
            )
        return (
            original["route_id"],
            original["requested_mode"],
            original["state"],
        )

    def test_legacy_employer_route_choice_stays_singular_across_ordinary_retry(self):
        canonical_url = "https://careers.acme.test/jobs/424242"
        self._replace_routes_with_employer_aliases(
            (
                ("route-employer-a", "opaque-employer-a", canonical_url),
                (
                    "route-employer-b",
                    "opaque-employer-b",
                    "https://Careers.Acme.Test/jobs//424242/?utm_source=dice",
                ),
            ),
            (("listing-employer", "company-page", canonical_url),),
        )
        payload = {
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": "employer-legacy-choice-retry-1",
            "expected_profile_version": self.profile_version,
            "route_mode": "ALL_DISTINCT",
        }
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            admitted = client.post("/applications", json=payload)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            routes_response = client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            )
            self.assertEqual(
                routes_response.status_code, 200, routes_response.text,
            )
            option = routes_response.json()["all_options"][0]
            canonical_key = canonical_destination_key(option["preferred_route"])
            legacy_key = route_underlying_key({
                "company_id": COMPANY_ID,
                "requisition": "opaque-employer-a",
            })
            self.assertNotEqual(legacy_key, canonical_key)
            route_id, requested_mode, state = (
                self._set_legacy_confirmed_route_choice(
                    data["application_id"], legacy_key,
                )
            )
            before_application, before_choices, before_documents = (
                self._channel_rows(data["application_id"])
            )
            self.assertEqual(len(before_choices), 1)
            self.assertEqual(before_choices[0]["underlying_key"], legacy_key)

            retried = client.post("/applications", json={
                **payload, "request_id": "employer-legacy-choice-retry-2",
            })
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(
                retried.json()["application_channel_mode"], "SAME_CHANNEL",
            )
            self.assertEqual(
                retried.json()["application_id"], data["application_id"],
            )
            completed = execute_operation(retried.json()["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            self.assertFalse(apply_mock.called)
            application, choices, documents = self._channel_rows(
                data["application_id"],
            )
            self.assertEqual(application, before_application)
            self.assertEqual(documents, before_documents)
            self.assertEqual(len(choices), 1)
            self.assertEqual(choices[0]["id"], before_choices[0]["id"])
            self.assertEqual(choices[0]["underlying_key"], legacy_key)
            self.assertEqual(choices[0]["route_id"], route_id)
            self.assertEqual(choices[0]["requested_mode"], requested_mode)
            self.assertEqual(choices[0]["state"], state)
            self.assertEqual(choices[0]["created_at"], "2026-12-01T12:00:00Z")
            self.assertEqual(
                choices[0]["underlying_key"],
                route_underlying_key({
                    "company_id": COMPANY_ID,
                    "requisition": "opaque-employer-a",
                }),
            )
            readback = client.get(
                f"/profiles/fixture/applications/{data['application_id']}",
            )
            self.assertEqual(readback.status_code, 200, readback.text)
            detail = readback.json()
            self.assertEqual(detail["state"], "CONFIRMED")
            self.assertEqual(
                [choice["underlying_key"] for choice in detail["route_choices"]],
                [legacy_key],
            )
            explanation = detail["route_explanation"]
            self.assertEqual(explanation["route_choice_count"], 1)
            self.assertEqual(
                explanation["primary_destination_key"], canonical_key,
            )
            self.assertIs(explanation["selected_route_known"], True)
            self.assertEqual(
                explanation["destinations"][0]["persisted_route_choice_count"], 1,
            )
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])

    def test_legacy_employer_route_choice_keeps_blocked_destination_blocked_on_retry(self):
        canonical_url = "https://careers.acme.test/jobs/424242"
        self._replace_routes_with_employer_aliases(
            (
                ("route-employer-a", "opaque-employer-a", canonical_url),
                (
                    "route-employer-b",
                    "opaque-employer-b",
                    "https://Careers.Acme.Test/jobs//424242/?utm_source=dice",
                ),
            ),
            (("listing-employer", "company-page", canonical_url),),
        )
        payload = {
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": "employer-legacy-blocked-retry-1",
            "expected_profile_version": self.profile_version,
            "route_mode": "ALL_DISTINCT",
        }
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("All Sources admission must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            admitted = client.post("/applications", json=payload)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            data = admitted.json()
            completed = execute_operation(data["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            routes_response = client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            )
            self.assertEqual(
                routes_response.status_code, 200, routes_response.text,
            )
            option = routes_response.json()["all_options"][0]
            canonical_key = canonical_destination_key(option["preferred_route"])
            legacy_key = route_underlying_key({
                "company_id": COMPANY_ID,
                "requisition": "opaque-employer-a",
            })
            self._set_legacy_confirmed_route_choice(
                data["application_id"], legacy_key,
            )
            with self.store.engine.begin() as connection:
                upsert(connection, m.routes, {
                    "id": "route-legacy-blocked",
                    "job_id": self.job_id,
                    "company_id": COMPANY_ID,
                    "provider": "job-board",
                    "tenant": "board",
                    "requisition": "OTHER-1",
                    "url": "https://redirect.example/apply/other",
                })
                upsert(connection, m.postings, {
                    "id": "listing-legacy-blocked",
                    "job_id": self.job_id,
                    "source": "mystery-board",
                    "source_job_id": "mystery-1",
                    "source_url": "https://mystery.example.invalid/1",
                    "application_url": "https://redirect.example/apply/other",
                    "raw": {"source": "mystery-board", "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
            routes_body = client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            ).json()
            self.assertEqual(routes_body["distinct_count"], 2)
            options = {
                item["underlying_key"]: item
                for item in routes_body["all_options"]
            }
            self.assertIn(canonical_key, options)
            self.assertEqual(
                {alias["id"] for alias in options[canonical_key]["aliases"]},
                {"route-employer-a", "route-employer-b"},
            )
            blocked_keys = set(options) - {canonical_key}
            self.assertEqual(len(blocked_keys), 1)
            blocked_key = next(iter(blocked_keys))
            self.assertEqual(
                [alias["id"] for alias in options[blocked_key]["aliases"]],
                ["route-legacy-blocked"],
            )
            before = self.snapshot()

            retried = client.post("/applications", json={
                **payload, "request_id": "employer-legacy-blocked-retry-2",
            })
            self.assertEqual(retried.status_code, 409, retried.text)
            self.assertEqual(
                retried.json()["detail"],
                "APPLICATION_CHANNEL_EVIDENCE_REQUIRED",
            )
            self.assertEqual(self.snapshot(), before)
            readback = client.get(
                f"/profiles/fixture/applications/{data['application_id']}",
            )
            self.assertEqual(readback.status_code, 200, readback.text)
            detail = readback.json()
            self.assertEqual(detail["state"], "CONFIRMED")
            self.assertEqual(detail["route_id"], option["preferred_route"]["id"])
            self.assertEqual(
                [choice["underlying_key"] for choice in detail["route_choices"]],
                [legacy_key],
            )
            explanation = detail["route_explanation"]
            self.assertEqual(explanation["destination_count"], 2)
            self.assertEqual(explanation["route_choice_count"], 1)
            self.assertEqual(
                explanation["primary_destination_key"], canonical_key,
            )
            self.assertIs(explanation["selected_route_known"], True)
            by_key = {
                item["destination_key"]: item
                for item in explanation["destinations"]
            }
            self.assertIs(
                by_key[canonical_key]["selected_for_application"], True,
            )
            self.assertEqual(
                by_key[canonical_key]["persisted_route_choice_count"], 1,
            )
            self.assertIs(
                by_key[blocked_key]["selected_for_application"], False,
            )
            self.assertIs(
                by_key[blocked_key]["primary_for_application"], False,
            )
            self.assertEqual(
                by_key[blocked_key]["persisted_route_choice_count"], 0,
            )
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(apply_mock.called)
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])

    def test_plain_reprepare_after_profile_change_avoids_stale_reviewed_collision(self):
        self.remove_routes(ROUTE_LEVER, ROUTE_UNPROVEN)
        with self.store.engine.begin() as connection:
            record_company_name_confirmation(
                connection, "fixture", COMPANY_ID, COMPANY_NAME, self.job_id,
            )
        profile = self.store.profile("fixture")
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("Preparation must not submit"),
            ) as apply_mock,
            self.client() as client,
        ):
            admitted = client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "reviewed-collision-prepare-1",
                "expected_profile_version": profile["version"],
                "route_mode": "ALL_DISTINCT",
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)
            application_id = admitted.json()["application_id"]
            completed = execute_operation(admitted.json()["operation_id"])
            self.assertEqual(completed["status"], "COMPLETED", completed)
            base = self.store.application(application_id)
            self.assertEqual(base["document_version"], 1)
            with self.store.engine.connect() as connection:
                before_documents = [
                    dict(row)
                    for row in connection.execute(
                        select(m.documents).where(
                            m.documents.c.application_id == application_id,
                        ).order_by(m.documents.c.id),
                    ).mappings()
                ]
            self.assertEqual(
                {row["kind"] for row in before_documents},
                {"resume", "cover-letter"},
            )
            detail = client.get(
                f"/jobs/{self.job_id}", params={"profile_id": "fixture"},
            )
            self.assertEqual(detail.status_code, 200, detail.text)
            preview_body = {
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": detail.json()[
                    "cover_letter_preview_fingerprint"
                ],
                "style": "warm",
                "length": "concise",
            }
            preview_response = client.post(
                f"/profiles/fixture/jobs/{self.job_id}/cover-letter-preview",
                json=preview_body,
            )
            self.assertEqual(
                preview_response.status_code, 200, preview_response.text,
            )
            edited_text = preview_response.json()["preview_text"] + "\n\nPython"
            approval = client.post(
                f"/profiles/fixture/applications/{application_id}/cover-letter-reviews",
                json={
                    **preview_body,
                    "expected_base_document_version": base["document_version"],
                    "preview_sha256": hashlib.sha256(
                        edited_text.encode("utf-8"),
                    ).hexdigest(),
                    "reviewed_text": edited_text,
                    "request_id": "reviewed-collision-approval-1",
                },
            )
            self.assertEqual(approval.status_code, 201, approval.text)
            reviewed = approval.json()
            self.assertEqual(
                reviewed["version"], base["document_version"] + 1,
            )
            changed_profile = deepcopy(profile)
            changed_profile["facts"].append({
                "id": "newly-approved-collision-fact",
                "kind": "skill",
                "text": "Rust",
                "source": "updated synthetic fixture",
                "verified": True,
                "user_approved": True,
                "confidence": 95,
            })
            new_version = self.store.save_profile(changed_profile)
            self.assertNotEqual(new_version, profile["version"])
            changed_profile = self.store.profile("fixture")
            self.assertEqual(blocked, [])

        self.store.engine.dispose()
        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        with (
            block_outside_network() as blocked,
            patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError("Preparation must not submit"),
            ) as apply_mock,
            TestClient(create_app(
                reopened, self.origin, self.root, operation_mode="FIXTURE",
            )) as client,
        ):
            current = reopened.application(application_id)
            reprepared = client.post(
                f"/profiles/fixture/applications/{application_id}/reprepare",
                json={
                    "expected_document_version": current["document_version"],
                    "expected_application_profile_version": current[
                        "profile_version"
                    ],
                    "expected_profile_version": changed_profile["version"],
                    "expected_state": current["state"],
                },
            )
            self.assertEqual(reprepared.status_code, 200, reprepared.text)
            updated = reopened.application(application_id)
            self.assertEqual(
                updated["document_version"], reviewed["version"] + 1,
            )
            self.assertEqual(
                updated["profile_version"], changed_profile["version"],
            )
            with reopened.engine.connect() as connection:
                rows = [
                    dict(row)
                    for row in connection.execute(
                        select(m.documents).where(
                            m.documents.c.application_id == application_id,
                        ).order_by(m.documents.c.id),
                    ).mappings()
                ]
            old_revision = [
                row for row in rows if row["version"] == base["document_version"]
            ]
            self.assertEqual(old_revision, before_documents)
            reviewed_rows = [
                row for row in rows if row["id"] == reviewed["document_id"]
            ]
            self.assertEqual(len(reviewed_rows), 1)
            self.assertEqual(reviewed_rows[0]["version"], reviewed["version"])
            self.assertEqual(
                reviewed_rows[0]["profile_version"], profile["version"],
            )
            current_revision = [
                row for row in rows
                if row["version"] == updated["document_version"]
            ]
            self.assertEqual(len(current_revision), 2)
            self.assertEqual(
                {(row["kind"], row["profile_version"])
                 for row in current_revision},
                {
                    ("resume", changed_profile["version"]),
                    ("cover-letter", changed_profile["version"]),
                },
            )
            self.assertEqual(
                {row["id"] for row in current_revision},
                {
                    identity(application_id, "resume", updated["document_version"]),
                    identity(
                        application_id, "cover-letter",
                        updated["document_version"],
                    ),
                },
            )
            self.assertFalse(apply_mock.called)
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)
            self.assertEqual(blocked, [])


if __name__ == "__main__":
    unittest.main()
