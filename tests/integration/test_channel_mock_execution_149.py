"""Distinct synthetic channels execute and keep independent MOCK receipts.

MJ-REQ-148 / issue #149: an explicit SEPARATE_APPLICATIONS profile policy
tracks two evidence-proven local MOCK-ATS channels as separate applications
and lets each channel complete its own owned mock execution and receipt after
one profile-policy opt-in. The test uses only the loopback fixture server and
the existing supported product APIs; external submission remains OFF.

The production default ``MJOBS_SUBMISSION_COMPANY_LIMIT=1`` remains in force
and refuses a second same-company daily submission. This test explicitly
scopes the existing configurable cap to 2 only inside its isolated patched
process environment so two distinct channels can each complete one synthetic
MOCK operation, and its cleanup restores every patched environment value.
"""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import httpx

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.applications.configuration import configured_submission_policy
from services.company_discovery.domains import (
    record_company_domain,
    record_company_name_confirmation,
)
from services.company_discovery.sources import register_ats_tenant
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class DistinctChannelMockExecution149Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-channel-mock-149-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_url = f"sqlite:///{(self.root / 'channels.db').as_posix()}"
        self.store = Store(self.db_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))

        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        self.company_id = "company-mock-channel-149"
        self.company_name = "Example Systems Inc."
        self.job_id = identity("mock-channel-149", "job")
        self.route_a = "route-mock-channel-a-149"
        self.route_b = "route-mock-channel-b-149"
        self.routes = {self.route_a: "A", self.route_b: "B"}

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id,
                "name": self.company_name,
                "domain": "mock-channel-149.example",
            })
            upsert(connection, m.jobs, {
                "id": self.job_id,
                "company_id": self.company_id,
                "requisition": "A",
                "title": "Python Developer",
                "description": (
                    "Required: Python and SQL. Responsibilities: Build and "
                    "support Python and SQL systems."
                ),
                "skills": ["Python", "SQL"],
                "location": "United States",
                "remote_type": "REMOTE",
                "attributes": {"fictional": True},
            })
            for route_id, requisition in self.routes.items():
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": self.job_id,
                    "company_id": self.company_id,
                    "provider": "mock-ats",
                    "tenant": "example",
                    "requisition": requisition,
                    "url": f"{self.origin}/ats/apply/{requisition}",
                })
        register_ats_tenant(
            self.store,
            self.company_id,
            provider="mock-ats",
            tenant_identifier="example",
            organization_identifier="example",
            board_identifier="example",
            confidence=0.95,
            evidence=[self.origin + "/ats/example"],
        )
        record_company_domain(
            self.store,
            self.company_id,
            "mock-channel-149.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["synthetic distinct-channel employer domain"],
        )
        with self.store.engine.begin() as connection:
            record_company_name_confirmation(
                connection,
                "fixture",
                self.company_id,
                self.company_name,
                self.job_id,
                now(),
            )

        self.assertEqual(configured_submission_policy(environ={}).company_limit, 1)
        # Production default MJOBS_SUBMISSION_COMPANY_LIMIT=1 still refuses a
        # second same-company daily submission. Two genuinely distinct channels
        # need the existing configurable cap scoped to 2 only in this isolated
        # test environment; cleanup restores every patched variable. External
        # submission remains OFF and all other admission gates remain default.
        patched_environment = {
            "MJOBS_DATABASE_URL": self.db_url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
            "MJOBS_SUBMISSION_COMPANY_LIMIT": "2",
        }
        self._environment_before = {
            key: (key in os.environ, os.environ.get(key))
            for key in patched_environment
        }
        self.environment = patch.dict(os.environ, patched_environment)
        self.environment.start()
        self.addCleanup(self._assert_environment_restored)
        self.addCleanup(self.environment.stop)

    def _assert_environment_restored(self):
        for key, (present, value) in self._environment_before.items():
            self.assertEqual(key in os.environ, present, key)
            if present:
                self.assertEqual(os.environ.get(key), value, key)

    @staticmethod
    def _json(response, status=200):
        assert response.status_code == status, response.text
        return response.json()

    def _profile_payload(self, profile, channel_policy):
        return {
            "id": profile["id"],
            "name": profile["name"],
            "email": profile["email"],
            "expected_version": profile["version"],
            "facts": [
                {
                    key: fact[key]
                    for key in (
                        "id", "text", "kind", "source", "verified",
                        "user_approved", "confidence",
                    )
                }
                for fact in profile["facts"]
            ],
            "answers": [
                {
                    key: answer[key]
                    for key in (
                        "id", "question", "text", "source", "verified",
                        "user_approved", "confidence",
                    )
                    if key in answer
                }
                for answer in profile["answers"]
            ],
            "preferences": {
                **(profile.get("preferences") or {}),
                "application_channel_policy": channel_policy,
            },
        }

    def test_two_proven_channels_submit_independently_and_keep_receipts_after_reopen(self):
        app = create_app(
            self.store,
            self.origin,
            self.root,
            "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            profile = self._json(client.get("/profiles/fixture"))
            self.assertEqual(
                (profile.get("preferences") or {}).get("application_channel_policy"),
                "SINGLE_APPLICATION",
            )
            saved = self._json(client.put(
                "/profiles",
                json=self._profile_payload(profile, "SEPARATE_APPLICATIONS"),
            ))
            self.assertEqual(saved["id"], "fixture")
            self.assertEqual(
                self._json(client.get("/profiles/fixture"))["preferences"][
                    "application_channel_policy"
                ],
                "SEPARATE_APPLICATIONS",
            )
            current_profile = self.store.profile("fixture")
            with self.store.engine.begin() as connection:
                upsert(connection, m.matches, {
                    "id": identity(self.job_id, "fixture", current_profile["version"]),
                    "job_id": self.job_id,
                    "profile_id": "fixture",
                    "profile_version": current_profile["version"],
                    "score": 95,
                    "missing": [],
                    "components": {},
                })

            plan = self._json(client.get(
                f"/jobs/{self.job_id}/routes",
                params={"profile_id": "fixture"},
            ))
            self.assertEqual(plan["distinct_count"], 2)
            selected = [option["preferred_route"] for option in plan["selected"]]
            self.assertEqual(
                {route["id"] for route in selected},
                {self.route_a, self.route_b},
            )
            self.assertEqual({route["authority"] for route in selected}, {"VERIFIED_ATS"})

            prepared = self._json(client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "mock-channels-149-prepare",
                "route_mode": "ALL_DISTINCT",
            }), 202)
            self.assertEqual(prepared["route_mode"], "ALL_DISTINCT")
            self.assertEqual(set(prepared["route_ids"]), {self.route_a, self.route_b})
            application_ids = prepared["application_ids"]
            self.assertEqual(len(application_ids), 2)
            self.assertEqual(len(set(application_ids)), 2)
            self.assertEqual(
                execute_operation(prepared["operation_id"])["status"],
                "COMPLETED",
            )

            by_route = {}
            for application_id in application_ids:
                detail = self._json(client.get(
                    f"/profiles/fixture/applications/{application_id}"
                ))
                self.assertEqual(detail["state"], "PREPARED")
                self.assertEqual(detail["target"], "MOCK")
                self.assertIn(detail["route_id"], self.routes)
                self.assertIsNotNone(detail["channel_identity"])
                by_route[detail["route_id"]] = (application_id, detail)
            self.assertEqual(set(by_route), {self.route_a, self.route_b})
            self.assertEqual(
                len({detail["channel_identity"] for _, detail in by_route.values()}),
                2,
            )

            receipts = {}
            for index, (route_id, requisition) in enumerate(sorted(self.routes.items())):
                application_id, _ = by_route[route_id]
                record_mock_slot_reviews(self.store, application_id, self.origin)
                queued = self._json(client.post(
                    f"/profiles/fixture/applications/{application_id}/mock-run",
                    json={
                        "submit": True,
                        "request_id": f"mock-channels-149-submit-{index}",
                    },
                ), 202)
                self.assertIs(queued["external_submission_enabled"], False)
                self.assertEqual(
                    execute_operation(queued["operation_id"])["status"],
                    "COMPLETED",
                )
                detail = self._json(client.get(
                    f"/profiles/fixture/applications/{application_id}"
                ))
                self.assertEqual(detail["state"], "CONFIRMED")
                confirmation = detail["confirmation"]
                self.assertEqual(confirmation["submission_count"], 1)
                self.assertEqual(
                    urlsplit(confirmation["confirmation_url"]).path,
                    f"/ats/submit/{requisition}",
                )
                self.assertEqual(
                    confirmation["reference_number"],
                    "MOCK-" + application_id[:16],
                )
                receipts[application_id] = {
                    "route_id": route_id,
                    "request_id": f"mock-channels-149-submit-{index}",
                    "operation_id": queued["operation_id"],
                    "confirmation": confirmation,
                }
            self.assertEqual(
                len({row["confirmation"]["reference_number"] for row in receipts.values()}),
                2,
            )
            self.assertEqual(
                len({row["operation_id"] for row in receipts.values()}),
                2,
            )
            self.assertEqual(
                self._json(client.get("/settings"))["external_submission_enabled"],
                False,
            )
            self.assertEqual(
                httpx.get(
                    self.origin + "/_test/request-counts",
                    trust_env=False,
                ).json(),
                {"review": 2, "submit": 2},
            )
            before_reopen = {
                application_id: self._json(client.get(
                    f"/profiles/fixture/applications/{application_id}"
                ))
                for application_id in application_ids
            }

        self.store.engine.dispose()
        reopened = Store(self.db_url)
        self.addCleanup(reopened.engine.dispose)
        with TestClient(create_app(
            reopened,
            self.origin,
            self.root,
            "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )) as client:
            self.assertEqual(
                self._json(client.get("/profiles/fixture"))["preferences"][
                    "application_channel_policy"
                ],
                "SEPARATE_APPLICATIONS",
            )
            listing = self._json(client.get(
                "/applications",
                params={"profile_id": "fixture"},
            ))["applications"]
            self.assertEqual(
                {row["id"] for row in listing},
                set(application_ids),
            )
            self.assertEqual({row["state"] for row in listing}, {"CONFIRMED"})
            job_detail = self._json(client.get(
                f"/jobs/{self.job_id}",
                params={"profile_id": "fixture"},
            ))
            self.assertEqual(
                {row["id"] for row in job_detail["applications"]},
                set(application_ids),
            )
            self.assertEqual(
                {row["route_id"] for row in job_detail["applications"]},
                {self.route_a, self.route_b},
            )

            for application_id, receipt in receipts.items():
                detail = self._json(client.get(
                    f"/profiles/fixture/applications/{application_id}"
                ))
                self.assertEqual(detail["state"], "CONFIRMED")
                self.assertEqual(detail["route_id"], receipt["route_id"])
                self.assertEqual(
                    detail["channel_identity"],
                    before_reopen[application_id]["channel_identity"],
                )
                self.assertEqual(
                    detail["confirmation"],
                    receipt["confirmation"],
                )
                history = self._json(client.get(
                    f"/profiles/fixture/applications/{application_id}/attempt-history"
                ))
                self.assertIs(history["external_submission_enabled"], False)
                self.assertEqual(len(history["attempts"]), 1)
                attempt = history["attempts"][0]
                self.assertEqual(attempt["application_id"], application_id)
                self.assertEqual(attempt["route_id"], receipt["route_id"])
                self.assertEqual(attempt["state"], "CONFIRMED")
                self.assertEqual(attempt["mode"], "MOCK_SUBMISSION")
                self.assertEqual(attempt["current_step"], "VERIFY_CONFIRMATION")
                mock_run = self._json(client.get(
                    f"/profiles/fixture/applications/{application_id}/mock-runs/"
                    + receipt["request_id"]
                ))
                self.assertEqual(mock_run["operation_id"], receipt["operation_id"])
                self.assertEqual(mock_run["state"], "COMPLETED")
                self.assertIs(mock_run["replayed"], True)
                self.assertIs(mock_run["external_submission_enabled"], False)
                operation = self._json(client.get(
                    f"/operations/{receipt['operation_id']}"
                ))
                self.assertEqual(operation["kind"], "APPLY_MOCK")
                self.assertEqual(operation["entity_id"], application_id)
                self.assertEqual(operation["state"], "COMPLETED")

            dedup = self._json(client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "mock-channels-149-dedup-all",
                "route_mode": "ALL_DISTINCT",
            }), 202)
            self.assertEqual(dedup["application_channel_mode"], "SAME_CHANNEL")
            self.assertEqual(
                set(dedup["application_ids"]),
                set(application_ids),
            )
            self.assertEqual(
                set(dedup["route_ids"]),
                {self.route_a, self.route_b},
            )
            self.assertEqual(
                execute_operation(dedup["operation_id"])["status"],
                "COMPLETED",
            )
            self.assertEqual(reopened.count("applications"), 2)

            single = self._json(client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": self.job_id,
                "request_id": "mock-channels-149-dedup-route-a",
                "route_mode": "THIS_ROUTE",
                "route_id": self.route_a,
            }), 202)
            self.assertEqual(single["application_channel_mode"], "SAME_CHANNEL")
            self.assertEqual(
                single["application_id"],
                by_route[self.route_a][0],
            )
            self.assertEqual(
                execute_operation(single["operation_id"])["status"],
                "COMPLETED",
            )
            self.assertEqual(reopened.count("applications"), 2)
            for application_id in application_ids:
                self.assertEqual(
                    self._json(client.get(
                        f"/profiles/fixture/applications/{application_id}"
                    ))["confirmation"],
                    receipts[application_id]["confirmation"],
                )
            self.assertEqual(
                httpx.get(
                    self.origin + "/_test/request-counts",
                    trust_env=False,
                ).json(),
                {"review": 2, "submit": 2},
            )


if __name__ == "__main__":
    unittest.main()
