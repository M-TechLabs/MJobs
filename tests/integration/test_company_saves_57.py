"""Profile-scoped company saves and their bounded discovery trigger."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.company_preferences import create_company_preferences_router
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.requests import list_discovery_requests
from services.company_discovery.domains import record_company_domain
from tests.integration.test_spine import PROFILE


class CompanySaves57Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-company-saves-57-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'company-saves.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({**deepcopy(PROFILE), "id": "other", "name": "Other"})
        self.profile = self.store.profile("fixture")
        self.company_id = "synthetic-company"
        self.job_id = "synthetic-job"
        self.posting_id = "synthetic-posting"
        self.candidate_id = "synthetic-candidate"
        stamp = "2026-12-13T00:00:00Z"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=self.company_id, name="Synthetic Employer", domain=""))
            connection.execute(m.company_sources.insert().values(
                id="synthetic-source", company_id=self.company_id, provider="rss",
                tenant="synthetic", endpoint="https://board.example/feed",
                collection_strategy="RSS", discovered_automatically=True, last_success=stamp))
            connection.execute(m.jobs.insert().values(
                id=self.job_id, company_id=self.company_id, requisition="synthetic-1",
                title="Synthetic Engineer", description="Synthetic fixture only", skills=[],
                location="Remote", remote_type="REMOTE",
                attributes={"source_resolution": {"selected_candidate_id": self.candidate_id}}))
            connection.execute(m.postings.insert().values(
                id=self.posting_id, job_id=self.job_id, source="synthetic-source",
                source_job_id="synthetic-1", source_url="https://board.example/jobs/1",
                application_url="https://board.example/jobs/1", raw={}, fetched_at=stamp))
            connection.execute(m.posting_snapshots.insert().values(
                id="synthetic-snapshot", posting_id=self.posting_id, raw={},
                sha256="a" * 64, retrieved_at=stamp))
            connection.execute(m.source_quality_observations.insert().values(
                id="synthetic-quality", company_source_id="synthetic-source",
                source_endpoint="https://board.example/feed", observed_at=stamp,
                succeeded=True, available=True))
            connection.execute(m.posting_value_candidates.insert().values(
                id=self.candidate_id, posting_id=self.posting_id,
                posting_snapshot_id="synthetic-snapshot", company_source_id="synthetic-source",
                quality_observation_id="synthetic-quality", observed_at=stamp,
                normalized={"attributes": {"source_endpoint": "https://board.example/feed"}},
                application_url="https://board.example/jobs/1"))
        app = FastAPI()
        app.include_router(create_company_preferences_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.url = f"/profiles/fixture/companies/{self.company_id}/saved"

    def payload(self, request_id="save-1", **changes):
        return {
            "profile_version": self.profile["version"],
            "job_id": self.job_id,
            "posting_id": self.posting_id,
            "candidate_id": self.candidate_id,
            "request_id": request_id,
            "saved": True,
            **changes,
        }

    def saved_url(self, profile_id, company_id):
        return (f"/profiles/{quote(profile_id, safe='')}/companies/"
                f"{quote(company_id, safe='')}/saved")

    def test_boundary_whitespace_scope_ids_remain_exact_and_unknown_scopes_do_not_write(self):
        padded_profile_id = " fixture "
        self.store.save_profile({**deepcopy(PROFILE), "id": padded_profile_id,
                                 "email": "padded@example.test"})
        padded_version = self.store.profile(padded_profile_id)["version"]
        padded_url = self.saved_url(padded_profile_id, self.company_id)
        save = self.client.put(padded_url, json=self.payload(
            "padded-profile-save", profile_version=padded_version))
        self.assertEqual(save.status_code, 200, save.text)
        self.assertEqual(save.json()["profile_id"], padded_profile_id)
        self.assertFalse(save.json()["replayed"])
        self.assertTrue(self.client.get(padded_url).json()["saved"])
        self.assertFalse(self.client.get(self.url).json()["saved"])

        unknown_profile = self.saved_url("  fixture  ", self.company_id)
        missing_profile = self.client.put(unknown_profile, json=self.payload(
            "unknown-padded-profile", profile_version=self.profile["version"]))
        self.assertEqual(missing_profile.status_code, 404, missing_profile.text)
        unknown_company = self.saved_url("fixture", " synthetic-company ")
        missing_company = self.client.put(unknown_company, json=self.payload(
            "unknown-padded-company", profile_version=self.profile["version"]))
        self.assertEqual(missing_company.status_code, 404, missing_company.text)
        self.assertTrue(self.client.get(padded_url).json()["saved"])
        self.assertFalse(self.client.get(self.url).json()["saved"])

        with self.store.engine.connect() as connection:
            save_events = connection.execute(select(m.audit.c.entity_id).where(
                m.audit.c.action == "COMPANY_SAVED_STATE")).scalars().all()
            requests = connection.execute(select(
                m.company_discovery_requests.c.profile_id,
            )).scalars().all()
            operations = connection.execute(select(m.operations.c.id)).scalars().all()
        self.assertEqual(save_events, [padded_profile_id])
        self.assertEqual(requests, [padded_profile_id])
        self.assertEqual(operations, [])

    def test_saved_company_api_is_profile_scoped_and_replay_conflicts_are_rejected(self):
        initial = self.client.get(self.url)
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertFalse(initial.json()["saved"])
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["saved"])
        self.assertFalse(saved.json()["replayed"])
        replay = self.client.put(self.url, json=self.payload())
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(self.client.get(self.url).json()["candidate_id"], self.candidate_id)
        self.assertFalse(self.client.get(self.url.replace("fixture", "other")).json()["saved"])
        conflict = self.client.put(self.url, json=self.payload(saved=False))
        self.assertEqual(conflict.status_code, 409, conflict.text)

    def test_stale_foreign_and_unselected_canonical_context_are_rejected(self):
        self.assertEqual(self.client.put(self.url, json=self.payload(profile_version="stale")).status_code, 409)
        self.assertEqual(self.client.put(
            self.url.replace("fixture", "missing"), json=self.payload()).status_code, 404)
        self.assertEqual(self.client.put(
            self.url.replace(self.company_id, "foreign"), json=self.payload()).status_code, 404)
        self.assertEqual(self.client.put(self.url, json=self.payload(candidate_id="foreign-candidate")).status_code, 409)
        self.assertEqual(self.client.put(self.url, json=self.payload(posting_id="foreign-posting")).status_code, 422)
        self.assertEqual(self.client.put(self.url, json=self.payload(job_id="foreign-job")).status_code, 409)
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_stale_canonical_selection_fails_without_a_saved_state_or_request(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == self.job_id).values(
                attributes={"source_resolution": {"selected_candidate_id": "newer-candidate"}}))
        response = self.client.put(self.url, json=self.payload())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.client.get(self.url).json()["saved"], False)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "COMPANY_SAVED_STATE")).all(), [])
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_policy_off_persists_save_without_a_discovery_request(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {"company_discovery": {"company_discovery_enabled": False}}
        self.store.save_profile(profile)
        self.profile = self.store.profile("fixture")
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["saved"])
        self.assertEqual(saved.json()["discovery"]["status"], "NOT_QUEUED")
        self.assertEqual(list_discovery_requests(self.store), [])

    def test_unknown_origin_is_reviewed_and_approved_origin_uses_existing_outbox(self):
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["discovery"]["status"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(saved.json()["discovery"]["reason"], "EMPLOYER_ORIGIN_UNVERIFIED")
        self.assertEqual(list_discovery_requests(self.store)[0]["reasons"], ["USER_SAVED_COMPANY"])

    def test_replay_is_historical_receipt_while_get_reads_live_discovery_and_save_state(self):
        first = self.client.put(self.url, json=self.payload())
        self.assertEqual(first.status_code, 200, first.text)
        request = list_discovery_requests(self.store)[0]
        from services.company_discovery.requests import dismiss_discovery_request
        dismiss_discovery_request(self.store, request["id"], request["revision"])

        replay = self.client.put(self.url, json=self.payload())
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["discovery"]["status"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(self.client.get(self.url).json()["discovery"]["status"], "DISMISSED")

        self.assertEqual(self.client.put(
            self.url, json=self.payload("unsave-historical", saved=False)).status_code, 200)
        self.assertTrue(self.client.put(self.url, json=self.payload()).json()["saved"])
        self.assertFalse(self.client.get(self.url).json()["saved"])

    def test_event_timestamps_advance_when_the_clock_ties(self):
        tied_time = "2026-12-13T23:00:00+00:00"
        with patch("services.matching.company_saves.now", return_value=tied_time):
            saved = self.client.put(self.url, json=self.payload())
            unsaved = self.client.put(self.url, json=self.payload("tie-unsave", saved=False))
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(unsaved.status_code, 200, unsaved.text)
        self.assertGreater(unsaved.json()["updated_at"], saved.json()["updated_at"])
        self.assertFalse(self.client.get(self.url).json()["saved"])

    def test_ambiguous_legacy_timestamp_tie_fails_closed_instead_of_showing_arbitrary_state(self):
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        with self.store.engine.begin() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "COMPANY_SAVED_STATE")).mappings().one()
            payload = dict(event["payload"])
            payload["request_id"] = "legacy-tied-event"
            payload["saved"] = False
            connection.execute(m.audit.insert().values(
                id="legacy-tied-company-save", entity_id="fixture",
                action="COMPANY_SAVED_STATE", payload=payload,
                timestamp=event["timestamp"]))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {
            "detail": {"code": "COMPANY_SAVE_SERVICE_UNAVAILABLE"}})

    def test_malformed_persisted_discovery_status_returns_fixed_service_error(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {"company_discovery": {"company_discovery_enabled": False}}
        self.store.save_profile(profile)
        self.profile = self.store.profile("fixture")
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        with self.store.engine.begin() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "COMPANY_SAVED_STATE")).mappings().one()
            payload = dict(event["payload"])
            payload["discovery"] = {"request_id": None, "status": [], "reason": None}
            connection.execute(update(m.audit).where(
                m.audit.c.id == event["id"]).values(payload=payload))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {
            "detail": {"code": "COMPANY_SAVE_SERVICE_UNAVAILABLE"}})

    def test_approved_origin_uses_existing_outbox_without_dispatch(self):
        record_company_domain(self.store, self.company_id, "employer.example",
            "FIRST_PARTY_JOB_LINK", ["Synthetic canonical posting evidence"])
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["discovery"]["status"], "QUEUED")
        request = list_discovery_requests(self.store)[0]
        self.assertEqual(request["reasons"], ["USER_SAVED_COMPANY"])
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == request["operation_id"])).mappings().one()
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["params"]["trigger_reason"], "USER_SAVED_COMPANY")

    def test_cross_profile_coalescing_does_not_disclose_the_other_request(self):
        first = self.client.put(self.url, json=self.payload())
        self.assertEqual(first.status_code, 200, first.text)
        other_url = self.url.replace("fixture", "other")
        other_profile = self.store.profile("other")
        payload = self.payload("other-save", profile_version=other_profile["version"])
        second = self.client.put(other_url, json=payload)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["discovery"], {
            "request_id": None, "status": "NOT_QUEUED",
            "reason": "POLICY_OR_SOURCE_NOT_ELIGIBLE"})
        self.assertEqual(len(list_discovery_requests(self.store)), 1)

    def test_unsave_and_reopen_preserve_preference_and_other_profile_operations(self):
        record_company_domain(self.store, self.company_id, "employer.example",
            "FIRST_PARTY_JOB_LINK", ["Synthetic canonical posting evidence"])
        preference = self.client.put(
            f"/profiles/fixture/company-preferences/{self.company_id}",
            json={"status": "BLACKLISTED", "request_id": "blacklist-1"})
        self.assertEqual(preference.status_code, 200, preference.text)
        saved = self.client.put(self.url, json=self.payload())
        self.assertEqual(saved.status_code, 200, saved.text)
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="other-profile-operation", entity_id="other", action="AUTHORIZED_OPERATION",
                payload={"company_id": self.company_id}, timestamp="2026-12-13T00:01:00Z"))
        request = list_discovery_requests(self.store)[0]
        operation_id = request["operation_id"]
        self.assertIsNotNone(operation_id)
        unsaved = self.client.put(self.url, json=self.payload("unsave-1", saved=False))
        self.assertEqual(unsaved.status_code, 200, unsaved.text)
        self.assertFalse(unsaved.json()["saved"])
        self.assertEqual(self.client.get(self.url).json()["saved"], False)
        reopened = Store(self.store.url)
        try:
            app = FastAPI()
            app.include_router(create_company_preferences_router(reopened))
            with TestClient(app) as client:
                self.assertFalse(client.get(self.url).json()["saved"])
                self.assertEqual(client.put(self.url, json=self.payload("save-again")).status_code, 200)
            with reopened.engine.connect() as connection:
                preference_events = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == "fixture",
                    m.audit.c.action == "COMPANY_PREFERENCE")).mappings().all()
                operation = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.id == "other-profile-operation")).scalar_one()
                outbox = connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual(preference_events[0]["payload"]["status"], "BLACKLISTED")
            self.assertEqual(operation, "other-profile-operation")
            self.assertEqual(outbox["state"], "QUEUED")
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
