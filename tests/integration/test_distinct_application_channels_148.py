"""MJ-REQ-148 separately tracked applications for evidence-proven channels."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store, identity, upsert
from services.applications.submission_admission import authorize_submission
from services.applications.attempt_history import finish_attempt
from services.dedupe.routes import load_job_routes, route_channel_proof
from services.documents.errors import PreparationError
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.data_export import export_profile_backup
from services.profile_restore import build_restore_plan
from tests.integration.mock_admission_review_fixture import (
    ordinary_mock_test_profile, prepare_mock_admission_review,
)
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.tasks import execute_operation


def _profile(policy="SINGLE_APPLICATION", profile_id="fixture"):
    profile = ordinary_mock_test_profile(deepcopy(PROFILE))
    profile["id"] = profile_id
    profile["email"] = profile_id + "@example.test"
    profile.setdefault("preferences", {})["application_channel_policy"] = policy
    return profile


class DistinctApplicationsFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-channels-148-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'channels.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.profile = _profile("SEPARATE_APPLICATIONS")
        self.store.save_profile(self.profile)
        self.company_id = "company-148"
        self.job_id = identity("job", "148")
        self.route_gh = "route-gh-148"
        self.route_gh_alias = "route-gh-alias-148"
        self.route_lever = "route-lever-148"
        self.route_unproven = "route-unproven-148"
        lever_requisition = "123e4567-e89b-12d3-a456-426614174000"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id, "name": "Distinct Channel Co",
                "domain": "acme.test",
            })
            upsert(connection, m.company_domains, {
                "id": "domain-148", "company_id": self.company_id,
                "domain": "acme.test", "verified": True, "confidence": 1.0,
                "verification_method": "MANUAL",
                "first_seen_at": "2026-01-01T00:00:00Z",
                "evidence": ["https://acme.test"],
            })
            for tenant_id, provider, tenant in (
                ("tenant-gh-148", "greenhouse", "acme"),
                ("tenant-lever-148", "lever", "global:acme"),
            ):
                upsert(connection, m.company_ats_tenants, {
                    "id": tenant_id, "company_id": self.company_id,
                    "provider": provider, "tenant_identifier": tenant,
                    "organization_identifier": tenant, "board_identifier": tenant,
                    "confidence": 0.95,
                    "evidence": [f"https://{provider}.example/{tenant}"],
                    "first_seen_at": "2026-01-01T00:00:00Z",
                    "last_seen_at": "2026-01-01T00:00:00Z",
                })
            upsert(connection, m.jobs, {
                "id": self.job_id, "company_id": self.company_id,
                "requisition": "424242", "title": "Platform Engineer",
                "description": "Build reliable services with Python and SQL.",
                "skills": ["Python", "SQL"], "location": "Remote",
                "remote_type": "REMOTE", "attributes": {},
            })
            for route_id, provider, tenant, requisition, url in (
                (self.route_gh, "greenhouse", "acme", "424242",
                 "https://job-boards.greenhouse.io/acme/jobs/424242"),
                (self.route_gh_alias, "job-board", "board", "424242",
                 "https://redirect.example/apply/a"),
                (self.route_lever, "lever", "global:acme", lever_requisition,
                 "https://jobs.lever.co/acme/" + lever_requisition.upper() + "/apply"),
                (self.route_unproven, "job-board", "board", "OTHER-1",
                 "https://redirect.example/apply/other"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id, "job_id": self.job_id,
                    "company_id": self.company_id, "provider": provider,
                    "tenant": tenant, "requisition": requisition, "url": url,
                })
        verify_job_company(self.store, self.store.job(self.job_id))

    def routes_by_id(self):
        return {route["id"]: route for route in load_job_routes(
            self.store, self.job_id, "fixture",
        )}

    def proofs(self):
        return {route_id: route_channel_proof(route)
                for route_id, route in self.routes_by_id().items()}

    def prepare(self, route_id, **options):
        return prepare(
            self.store, self.job_id, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id=route_id, **options,
        )


class DistinctApplicationChannelPreparationTests(DistinctApplicationsFixture):
    def test_opt_in_persists_each_proven_channel_separately_and_survives_reopen(self):
        proofs = self.proofs()
        self.assertIsNotNone(proofs[self.route_gh])
        self.assertIsNone(proofs[self.route_gh_alias])
        self.assertNotEqual(proofs[self.route_gh], proofs[self.route_lever])
        self.assertIsNone(proofs[self.route_unproven])

        legacy_id = self.prepare(self.route_gh)
        self.assertEqual(legacy_id, identity(self.job_id, "fixture"))
        first = self.store.application(legacy_id)
        self.assertEqual(first["route_id"], self.route_gh)
        self.assertEqual(first["document_version"], 1)
        self.assertEqual(self.store.count("applications"), 1)

        channel_id = self.prepare(self.route_lever)
        expected_channel_id = identity(
            "application-channel", self.job_id, "fixture", proofs[self.route_lever],
        )
        self.assertEqual(channel_id, expected_channel_id)
        self.assertNotEqual(channel_id, legacy_id)
        self.assertEqual(self.store.count("applications"), 2)
        second = self.store.application(channel_id)
        self.assertEqual(second["route_id"], self.route_lever)
        self.assertEqual(second["state"], "PREPARED")
        self.assertEqual(second["document_version"], 1)
        self.assertEqual(self.store.application(legacy_id), first)
        self.assertEqual(
            {row["kind"] for row in application_documents(
                self.store, channel_id, self.root,
            )},
            {"resume", "cover-letter"},
        )
        self.assertEqual(
            {row["kind"] for row in application_documents(
                self.store, legacy_id, self.root,
            )},
            {"resume", "cover-letter"},
        )
        with self.store.engine.connect() as connection:
            audits = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == channel_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).mappings())
        self.assertEqual(len(audits), 1)
        payload = audits[0]["payload"]
        self.assertEqual(payload["route_channel_proof"], proofs[self.route_lever])
        self.assertEqual(payload["application_channel_policy"], "SEPARATE_APPLICATIONS")
        self.assertEqual(payload["application_channel_mode"], "NEW_SEPARATE_CHANNEL")

        alias_id = self.prepare(self.route_gh_alias)
        self.assertEqual(alias_id, legacy_id)
        aliased = self.store.application(legacy_id)
        self.assertEqual(aliased["route_id"], self.route_gh_alias)
        self.assertEqual(aliased["document_version"], 2)
        self.assertEqual(self.store.application(channel_id), second)
        self.assertEqual(self.store.count("applications"), 2)

        reopened = Store(self.url)
        try:
            self.assertEqual(reopened.count("applications"), 2)
            self.assertEqual(reopened.application(legacy_id)["route_id"],
                             self.route_gh_alias)
            self.assertEqual(reopened.application(channel_id)["route_id"],
                             self.route_lever)
            self.assertEqual(reopened.job_application_summary("fixture", self.job_id)["id"],
                             legacy_id)
            self.assertEqual(
                [row["id"] for row in reopened.job_application_summaries(
                    "fixture", self.job_id,
                )],
                [legacy_id, channel_id],
            )
            self.assertEqual(len(reopened.jobs("fixture")), 1)
            listed = reopened.applications("fixture")
            self.assertEqual(len(listed), 2)
            self.assertEqual({row["id"] for row in listed}, {legacy_id, channel_id})
            listed_by_id = {row["id"]: row for row in listed}
            self.assertEqual(listed_by_id[legacy_id]["route_provider"], "job-board")
            self.assertEqual(listed_by_id[channel_id]["route_provider"], "lever")
        finally:
            reopened.engine.dispose()

        before = (
            self.store.application(legacy_id),
            self.store.application(channel_id),
            self.store.count("documents"),
            self.store.count("audit_events"),
        )
        with self.assertRaises(PreparationError) as raised:
            self.prepare(self.route_unproven)
        self.assertEqual(raised.exception.code, "APPLICATION_CHANNEL_EVIDENCE_REQUIRED")
        self.assertEqual((
            self.store.application(legacy_id),
            self.store.application(channel_id),
            self.store.count("documents"),
            self.store.count("audit_events"),
        ), before)

    def test_default_policy_keeps_one_shared_application_anchor(self):
        profile = self.store.profile("fixture")
        profile["preferences"]["application_channel_policy"] = "SINGLE_APPLICATION"
        self.store.save_profile(profile)
        legacy_id = self.prepare(self.route_gh)
        rebound_id = self.prepare(self.route_lever)
        self.assertEqual(rebound_id, legacy_id)
        self.assertEqual(self.store.count("applications"), 1)
        application = self.store.application(legacy_id)
        self.assertEqual(application["route_id"], self.route_lever)
        self.assertEqual(application["document_version"], 2)

    def test_materials_rejected_for_one_channel_do_not_disturb_the_other(self):
        profile = self.store.profile("fixture")
        profile["facts"] = [fact for fact in profile["facts"] if fact["fact_id"] != "sql"]
        self.store.save_profile(profile)
        legacy_id = self.prepare(self.route_gh)
        first_documents = application_documents(self.store, legacy_id, self.root)
        first_application = self.store.application(legacy_id)
        profile = self.store.profile("fixture")
        profile["facts"] = []
        self.store.save_profile(profile)
        with self.assertRaises(PreparationError) as raised:
            self.prepare(self.route_lever)
        self.assertEqual(raised.exception.code, "DOCUMENT_NO_APPROVED_FACTS")
        self.assertEqual(self.store.count("applications"), 1)
        self.assertEqual(self.store.application(legacy_id), first_application)
        self.assertEqual(application_documents(self.store, legacy_id, self.root),
                         first_documents)

    def test_backup_restore_preserves_both_channel_applications(self):
        legacy_id = self.prepare(self.route_gh)
        channel_id = self.prepare(self.route_lever)
        backup = export_profile_backup(self.store, "fixture", output_dir=self.root)
        self.assertEqual(len(backup["applications"]), 2)
        plan = build_restore_plan(backup, "restored-149")
        restored_path = self.root / "restored.db"
        restored = Store(f"sqlite:///{restored_path.as_posix()}")
        try:
            restored.migrate()
            restored.bind_workspace_mode("FIXTURE")
            restored_output = self.root / "restored-output"
            restored_output.mkdir()
            apply_profile_restore(
                restored, plan, restored_output, "restore-request-148",
            )
            rows = restored.applications("restored-149")
            self.assertEqual(len(rows), 2)
            self.assertNotEqual(rows[0]["id"], rows[1]["id"])
            self.assertEqual(len({row["route_id"] for row in rows}), 2)
            self.assertEqual(
                {row["application_url"] for row in rows},
                {
                    self.routes_by_id()[self.route_gh]["url"],
                    self.routes_by_id()[self.route_lever]["url"],
                },
            )
            self.assertEqual({row["state"] for row in rows}, {"REVIEW_REQUIRED"})
            self.assertEqual(restored.count("documents"), 4)
        finally:
            restored.engine.dispose()


class DistinctApplicationChannelSubmissionTests(DistinctApplicationsFixture):
    def setUp(self):
        super().setUp()
        # Add a verified mock-ats tenant and two distinct mock channels.
        self.mock_a = "route-mock-a-148"
        self.mock_b = "route-mock-b-148"
        self.mock_c = "route-mock-c-148"
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_ats_tenants, {
                "id": "tenant-mock-148", "company_id": self.company_id,
                "provider": "mock-ats", "tenant_identifier": "example",
                "organization_identifier": "example", "board_identifier": "example",
                "confidence": 0.95, "evidence": ["https://mock-ats.example/example"],
                "first_seen_at": "2026-01-01T00:00:00Z",
                "last_seen_at": "2026-01-01T00:00:00Z",
            })
            for route_id, requisition in (
                (self.mock_a, "CH-1"), (self.mock_b, "CH-2"), (self.mock_c, "CH-3"),
            ):
                upsert(connection, m.routes, {
                    "id": route_id, "job_id": self.job_id,
                    "company_id": self.company_id, "provider": "mock-ats",
                    "tenant": "example", "requisition": requisition,
                    "url": f"http://127.0.0.1:18741/apply/{requisition}",
                })
        profile = self.store.profile("fixture")
        upsert_match = m.matches.insert().values(
            id=identity(self.job_id, "fixture", profile["version"]),
            job_id=self.job_id, profile_id="fixture",
            profile_version=profile["version"], score=95,
            missing=[], components={},
        )
        with self.store.engine.begin() as connection:
            connection.execute(upsert_match)

    def _ready_for_submit(self, application_id):
        self.store.transition(application_id, ["PREPARED"], "FILLING")
        self.store.transition(application_id, ["FILLING"], "READY_TO_SUBMIT")
        return self.store.application(application_id)

    def test_guarded_admission_gates_and_tracks_distinct_channels_separately(self):
        first_id = self.prepare(self.mock_a)
        second_id = self.prepare(self.mock_b)
        self.assertNotEqual(first_id, second_id)
        self._ready_for_submit(first_id)
        self._ready_for_submit(second_id)

        limits = {
            "MJOBS_SUBMISSION_HOURLY_LIMIT": "10000",
            "MJOBS_SUBMISSION_DAILY_LIMIT": "10000",
            "MJOBS_SUBMISSION_COMPANY_LIMIT": "10000",
        }
        with patch.dict(os.environ, {
            **limits,
            "MJOBS_SUBMISSION_MAX_APPLICATION_ROUTES_PER_CANONICAL_JOB": "2",
        }, clear=True):
            # Confidence gate still applies independently to the second channel.
            first_attempt = prepare_mock_admission_review(
                self.store, first_id, request_id="channel-attempt-a",
            )
            allowed = authorize_submission(
                self.store, first_id, 100, active_attempt_id=first_attempt,
            )
            self.assertTrue(allowed.allowed, allowed.reasons)
            self.assertEqual(self.store.application(first_id)["state"], "SUBMITTING")
            finish_attempt(
                self.store, first_attempt, self.store.application(first_id),
                error=ValueError("synthetic admission fixture stops before submit"),
            )

            second_attempt = prepare_mock_admission_review(
                self.store, second_id, request_id="channel-attempt-b",
            )
            denied = authorize_submission(
                self.store, second_id, 50, active_attempt_id=second_attempt,
            )
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.reasons, ("CONFIDENCE_BELOW_THRESHOLD",))
            self.assertEqual(self.store.application(second_id)["state"],
                             "READY_TO_SUBMIT")
            allowed_second = authorize_submission(
                self.store, second_id, 100, active_attempt_id=second_attempt,
            )
            self.assertTrue(allowed_second.allowed, allowed_second.reasons)
            self.assertEqual(self.store.application(second_id)["state"], "SUBMITTING")
            finish_attempt(
                self.store, second_attempt, self.store.application(second_id),
                error=ValueError("synthetic admission fixture stops before submit"),
            )

            with self.store.engine.connect() as connection:
                receipts = {
                    row["entity_id"]: row["payload"]
                    for row in connection.execute(select(m.audit).where(
                        m.audit.c.entity_id.in_((first_id, second_id)),
                        m.audit.c.action == "SUBMITTING",
                    )).mappings()
                }
            self.assertEqual(set(receipts), {first_id, second_id})
            self.assertNotEqual(
                receipts[first_id]["route_key_sha256"],
                receipts[second_id]["route_key_sha256"],
            )

            # The canonical-job route cap is still enforced across separate apps.
            third_id = self.prepare(self.mock_c)
            self.assertNotIn(third_id, (first_id, second_id))
            self._ready_for_submit(third_id)
            third_attempt = prepare_mock_admission_review(
                self.store, third_id, request_id="channel-attempt-c",
            )
            blocked = authorize_submission(
                self.store, third_id, 100,
                active_attempt_id=third_attempt,
            )
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reasons, ("APPLICATION_ROUTE_LIMIT_REACHED",))
        self.assertEqual(self.store.application(third_id)["state"], "READY_TO_SUBMIT")


class DistinctApplicationChannelApiTests(DistinctApplicationsFixture):
    def setUp(self):
        super().setUp()
        self.origin = "http://127.0.0.1:1"
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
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

    def _queue_and_run(self, route_id, request_id):
        legacy_id = identity(self.job_id, "fixture")
        response = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": self.job_id,
            "request_id": request_id, "route_mode": "THIS_ROUTE",
            "route_id": route_id,
        })
        self.assertEqual(response.status_code, 202, response.text)
        admitted = response.json()
        result = execute_operation(admitted["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        return admitted, legacy_id

    def test_all_distinct_queues_and_prepares_each_proven_channel_in_one_operation(self):
        rejected = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": self.job_id,
            "request_id": "all-distinct-channel-unproven-1",
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(
            rejected.json()["detail"], "APPLICATION_CHANNEL_EVIDENCE_REQUIRED",
        )
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.routes).where(
                m.routes.c.id.in_((self.route_gh_alias, self.route_unproven)),
            ))
            # Exercise genuinely bulk fan-out with more than two distinct
            # proven routes. This remains synthetic and reuses the verified
            # Greenhouse tenant already established by the fixture.
            upsert(connection, m.routes, {
                "id": "route-gh-148-second-requisition",
                "job_id": self.job_id,
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant": "acme",
                "requisition": "424243",
                "url": "https://job-boards.greenhouse.io/acme/jobs/424243",
            })

        response = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": self.job_id,
            "request_id": "all-distinct-channel-fanout-1",
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(response.status_code, 202, response.text)
        admitted = response.json()
        third_route = "route-gh-148-second-requisition"
        self.assertEqual(
            set(admitted["route_ids"]), {self.route_gh, self.route_lever, third_route},
        )
        proofs = self.proofs()
        expected_ids = [identity(self.job_id, "fixture")]
        expected_ids.extend(
            identity("application-channel", self.job_id, "fixture", proofs[route_id])
            for route_id in admitted["route_ids"][1:]
        )
        self.assertEqual(admitted["application_ids"], expected_ids)

        completed = execute_operation(admitted["operation_id"])
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(self.store.count("applications"), 3)
        self.assertEqual(
            {self.store.application(application_id)["route_id"]
             for application_id in expected_ids},
            {self.route_gh, self.route_lever, third_route},
        )

        replay = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": self.job_id,
            "request_id": "all-distinct-channel-fanout-1",
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["operation_id"], admitted["operation_id"])

    def test_all_distinct_worker_rechecks_channel_evidence_before_fanout(self):
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.routes).where(
                m.routes.c.id.in_((self.route_gh_alias, self.route_unproven)),
            ))
        response = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": self.job_id,
            "request_id": "all-distinct-channel-stale-1",
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(response.status_code, 202, response.text)
        admitted = response.json()
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.routes).where(
                m.routes.c.id == self.route_lever,
            ))

        completed = execute_operation(admitted["operation_id"])
        self.assertEqual(completed["status"], "DEAD_LETTERED", completed)
        self.assertEqual(self.store.count("applications"), 0)

    def test_api_queue_readback_reprepare_and_evidence_gate(self):
        proofs = self.proofs()
        first, legacy_id = self._queue_and_run(self.route_gh, "api-channel-gh")
        self.assertEqual(first["application_id"], legacy_id)
        self.assertEqual(first["application_channel_mode"], "NEW_PRIMARY")
        legacy_read = self.client.get(
            f"/profiles/fixture/applications/{legacy_id}"
        ).json()
        self.assertEqual(legacy_read["channel_identity"], proofs[self.route_gh])
        self.assertEqual(legacy_read["channel_evidence_authority"], "VERIFIED_ATS")

        second, _ = self._queue_and_run(self.route_lever, "api-channel-lever")
        channel_id = identity(
            "application-channel", self.job_id, "fixture", proofs[self.route_lever],
        )
        self.assertEqual(second["application_id"], channel_id)
        self.assertEqual(second["application_channel_mode"], "NEW_SEPARATE_CHANNEL")
        self.assertEqual(self.store.count("applications"), 2)
        channel_read = self.client.get(
            f"/profiles/fixture/applications/{channel_id}"
        ).json()
        self.assertEqual(channel_read["channel_identity"], proofs[self.route_lever])
        self.assertEqual(channel_read["route_id"], self.route_lever)

        job_detail = self.client.get(
            f"/jobs/{self.job_id}", params={"profile_id": "fixture"},
        )
        self.assertEqual(job_detail.status_code, 200, job_detail.text)
        detail = job_detail.json()
        self.assertEqual(detail["application"]["id"], legacy_id)
        self.assertEqual(
            [row["id"] for row in detail["applications"]],
            [legacy_id, channel_id],
        )
        self.assertEqual(
            {row["route_id"] for row in detail["applications"]},
            {self.route_gh, self.route_lever},
        )
        listing = self.client.get(
            "/applications", params={"profile_id": "fixture"},
        ).json()["applications"]
        self.assertEqual({row["id"] for row in listing}, {legacy_id, channel_id})

        legacy_before = self.store.application(legacy_id)
        reprepare = self.client.post(
            f"/profiles/fixture/applications/{channel_id}/reprepare", json={
                "expected_document_version": channel_read["document_version"],
                "expected_application_profile_version": channel_read["profile_version"],
                "expected_profile_version": self.store.profile("fixture")["version"],
                "expected_state": channel_read["state"],
            },
        )
        self.assertEqual(reprepare.status_code, 200, reprepare.text)
        self.assertEqual(reprepare.json()["id"], channel_id)
        self.assertEqual(
            reprepare.json()["document_version"],
            channel_read["document_version"],
        )
        self.assertEqual(self.store.application(legacy_id), legacy_before)

        refused = self.client.post("/applications", json={
            "profile_id": "fixture", "job_id": self.job_id,
            "request_id": "api-channel-unproven", "route_mode": "THIS_ROUTE",
            "route_id": self.route_unproven,
        })
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"], "APPLICATION_CHANNEL_EVIDENCE_REQUIRED")
        self.assertEqual(self.store.count("applications"), 2)
        operations = self.client.get(
            "/operations", params={"profile_id": "fixture"},
        )
        if operations.status_code == 200 and isinstance(operations.json(), dict):
            self.assertEqual(len(operations.json().get("operations", [])), 2)

    def _assert_channel_capture_rejected(self, request_id, application_url):
        legacy_id = self.prepare(self.route_gh)
        channel_id = self.prepare(self.route_lever)
        self.assertEqual(legacy_id, identity(self.job_id, "fixture"))
        self.assertNotEqual(channel_id, legacy_id)
        before = (
            self.store.application(legacy_id),
            self.store.application(channel_id),
        )
        payload = {
            "profile_id": "fixture",
            "request_id": request_id,
            "company": "Distinct Channel Co",
            "title": "Platform Engineer",
            "source": "MANUAL",
            "applied_at": "2026-10-03T12:00:00Z",
        }
        if application_url is not None:
            payload["application_url"] = application_url

        response = self.client.post("/applications/external", json=payload)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            (self.store.application(legacy_id),
             self.store.application(channel_id)),
            before,
        )
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit).where(
                m.audit.c.action == "EXTERNAL_APPLICATION_CAPTURE",
            )).all(), [])

    def test_external_capture_rejects_unmatched_route_when_channels_are_saved(self):
        route = self.routes_by_id()[self.route_unproven]
        self._assert_channel_capture_rejected(
            "external-unmatched-channel-148", route["url"],
        )

    def test_external_capture_rejects_company_title_match_with_missing_url_when_channels_are_saved(self):
        self._assert_channel_capture_rejected(
            "external-missing-url-ambiguous-channels-148", None,
        )

    def test_external_capture_rejects_company_title_match_with_unknown_url_when_channels_are_saved(self):
        self._assert_channel_capture_rejected(
            "external-unknown-url-ambiguous-channels-148",
            "https://unknown.example.test/apply/unmatched-148",
        )

    def test_profile_update_without_channel_policy_preserves_opt_in(self):
        profile = self.store.profile("fixture")
        payload = {
            "id": "fixture", "name": profile["name"], "email": profile["email"],
            "facts": [
                {key: fact[key] for key in (
                    "id", "text", "kind", "source", "verified",
                    "user_approved", "confidence",
                )}
                for fact in profile["facts"]
            ],
            "answers": [
                {key: answer[key] for key in (
                    "id", "question", "text", "source", "verified",
                    "user_approved", "confidence",
                ) if key in answer}
                for answer in profile["answers"]
            ],
            "expected_version": profile["version"],
            "preferences": {"application_route_preference": "PREFER_VERIFIED"},
        }
        response = self.client.put("/profiles", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.store.profile("fixture")
        self.assertEqual(
            saved["preferences"]["application_channel_policy"],
            "SEPARATE_APPLICATIONS",
        )
        self.assertEqual(saved["preferences"]["application_route_preference"],
                         "PREFER_VERIFIED")


if __name__ == "__main__":
    unittest.main()
