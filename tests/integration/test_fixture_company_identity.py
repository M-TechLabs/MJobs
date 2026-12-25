"""Explicit fixture company-name confirmation unlocks letters without weakening the gate."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    record_mock_slot_reviews,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class FixtureCompanyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-fixture-identity-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'identity.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(profile_with_exact_country_marked_ordinary(PROFILE))

    def test_exact_name_confirmation_and_rediscovery_keep_cover_letters_available(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job_b = next(row for row in self.store.jobs("fixture")
                         if row["requisition"] == "B")
            detail = self.store.job(job_b["id"], profile_id="fixture")
            with self.store.engine.connect() as connection:
                original_source = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.company_id == job_b["company_id"],
                    m.company_sources.c.provider == "mock-ats",
                )).mappings().one())
                original_counts = (
                    len(connection.execute(select(m.company_sources.c.id)).all()),
                    len(connection.execute(select(m.company_domains.c.id)).all()))
                original_postings = {
                    row["id"]: (row["source"], row["source_url"])
                    for row in connection.execute(select(m.postings).where(
                        m.postings.c.job_id == job_b["id"])).mappings()
                }
            with TestClient(create_app(
                self.store, origin, self.root, operation_mode="FIXTURE",
            )) as client:
                profile = self.store.profile("fixture")
                fingerprint = cover_letter_preview_fingerprint(detail)
                path = f"/profiles/fixture/jobs/{job_b['id']}/cover-letter-preview"
                blocked = client.post(path, json={
                    "expected_profile_version": profile["version"],
                    "expected_job_fingerprint": fingerprint,
                })
                self.assertEqual(blocked.status_code, 422, blocked.text)
                self.assertEqual(blocked.json()["detail"]["code"],
                                 "COVER_LETTER_COMPANY_UNVERIFIED")

                confirm_path = f"/profiles/fixture/jobs/{job_b['id']}/fixture-company-identity"
                wrong = client.post(confirm_path, json={
                    "confirmed_company_name": "Example Systems Inc. Renamed",
                })
                self.assertEqual(wrong.status_code, 409, wrong.text)
                self.assertEqual(wrong.json()["detail"],
                                 "FIXTURE_COMPANY_NAME_CONFIRMATION_REQUIRED")
                still_blocked = client.post(path, json={
                    "expected_profile_version": profile["version"],
                    "expected_job_fingerprint": fingerprint,
                })
                self.assertEqual(still_blocked.status_code, 422, still_blocked.text)

                confirmed = client.post(confirm_path, json={
                    "confirmed_company_name": job_b["company"],
                })
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                self.assertTrue(confirmed.json()["verified"])
            # Confirmation writes the profile's own row and nothing else.
            with self.store.engine.connect() as connection:
                self.assertEqual((
                    len(connection.execute(select(m.company_sources.c.id)).all()),
                    len(connection.execute(select(m.company_domains.c.id)).all())),
                    original_counts)

            # A later fixture re-discovery must keep the confirmation.
            discover(self.store, origin, "fixture")
            application_id = prepare(self.store, job_b["id"], "fixture", self.root)
            kinds = {row["kind"] for row in application_documents(
                self.store, application_id, self.root)}
            self.assertEqual(kinds, {"resume", "cover-letter"})
            with self.store.engine.connect() as connection:
                source = dict(connection.execute(select(m.company_sources).where(
                    m.company_sources.c.id == original_source["id"])).mappings().one())
                postings = {row["id"]: (row["source"], row["source_url"])
                            for row in connection.execute(select(m.postings).where(
                                m.postings.c.job_id == job_b["id"])).mappings()}
                aliases = list(connection.execute(select(m.company_aliases).where(
                    m.company_aliases.c.company_id == job_b["company_id"],
                )).mappings())
            self.assertEqual(source["career_url"], original_source["career_url"])
            for posting_id, identity in original_postings.items():
                self.assertEqual(postings[posting_id], identity)
            self.assertEqual(aliases, [])
            self.assertFalse(any(value[0].startswith("company-feed:")
                                 for value in postings.values()))

    def test_fixture_identity_requires_fixture_mode_and_known_job(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job_b = next(row for row in self.store.jobs("fixture")
                         if row["requisition"] == "B")
            personal_root = self.root / "personal"
            personal_root.mkdir()
            personal_store = Store(
                f"sqlite:///{(personal_root / 'personal.db').as_posix()}")
            self.addCleanup(personal_store.engine.dispose)
            personal_store.migrate()
            personal_store.bind_workspace_mode("PERSONAL")
            personal_store.save_profile(profile_with_exact_country_marked_ordinary(PROFILE))
            discover(personal_store, origin, "fixture")
            with TestClient(create_app(
                personal_store, origin, personal_root, operation_mode="PERSONAL",
            )) as personal:
                rejected = personal.post(
                    f"/profiles/fixture/jobs/{job_b['id']}/fixture-company-identity",
                    json={"confirmed_company_name": job_b["company"]},
                )
                self.assertEqual(rejected.status_code, 409, rejected.text)
                self.assertEqual(rejected.json()["detail"], "FIXTURE_WORKSPACE_REQUIRED")
            with TestClient(create_app(
                self.store, origin, self.root, operation_mode="FIXTURE",
            )) as fixture:
                missing = fixture.post(
                    "/profiles/fixture/jobs/missing-job/fixture-company-identity",
                    json={"confirmed_company_name": job_b["company"]},
                )
                self.assertEqual(missing.status_code, 404, missing.text)
                self.assertEqual(missing.json()["detail"], "FIXTURE_COMPANY_JOB_NOT_FOUND")

    def test_confirmed_fixture_identity_completes_mock_confirmation(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job_b = next(row for row in self.store.jobs("fixture")
                         if row["requisition"] == "B")
            with TestClient(create_app(
                self.store, origin, self.root, operation_mode="FIXTURE",
            )) as client:
                confirmed = client.post(
                    f"/profiles/fixture/jobs/{job_b['id']}/fixture-company-identity",
                    json={"confirmed_company_name": job_b["company"]},
                )
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                prepared = client.post("/applications", json={
                    "profile_id": "fixture", "job_id": job_b["id"],
                })
                self.assertEqual(prepared.status_code, 202, prepared.text)
                with patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": self.store.url,
                    "MJOBS_MOCK_ORIGIN": origin,
                    "MJOBS_OUTPUT_DIR": str(self.root),
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                }):
                    result = execute_operation(prepared.json()["operation_id"])
                self.assertEqual(result["status"], "COMPLETED", result)
                application_id = prepared.json()["application_id"]
                record_mock_slot_reviews(self.store, application_id, origin)
                queued = client.post(
                    f"/profiles/fixture/applications/{application_id}/mock-run",
                    json={"submit": True},
                )
                self.assertEqual(queued.status_code, 202, queued.text)
                with patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": self.store.url,
                    "MJOBS_MOCK_ORIGIN": origin,
                    "MJOBS_OUTPUT_DIR": str(self.root),
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                }):
                    run_result = execute_operation(queued.json()["operation_id"])
                self.assertEqual(run_result["status"], "COMPLETED", run_result)
                application = client.get(
                    f"/profiles/fixture/applications/{application_id}").json()
                self.assertEqual(application["state"], "CONFIRMED")
                self.assertEqual(application["confirmation"]["submission_count"], 1)


if __name__ == "__main__":
    unittest.main()
