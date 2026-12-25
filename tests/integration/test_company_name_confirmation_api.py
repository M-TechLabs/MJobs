"""Production exact-name confirmation route for verified-domain companies."""
import copy
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.company_context import company_name_verified
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from tests.integration.test_spine import PROFILE


class CompanyNameConfirmationApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-company-name-confirmation-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'confirmation.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile_version = self.store.save_profile(copy.deepcopy(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                 "email": "other@example.test"})
        self.domain = "employer.example"
        self.company_name = "Example Systems Inc."
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company", "name": self.company_name, "domain": self.domain,
            })
            upsert(connection, m.jobs, {
                "id": "job", "company_id": "company", "requisition": "REQ-1",
                "title": "Platform Engineer",
                "description": ("Responsibilities:\nMaintain Python systems.\n"
                                "Requirements:\nPython"),
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {"skill_evidence": "structured_required_skills",
                               "required_skills": ["Python"]},
            })
            upsert(connection, m.routes, {
                "id": "route", "job_id": "job", "company_id": "company",
                "provider": "greenhouse", "tenant": "example", "requisition": "REQ-1",
                "url": "https://employer.example/jobs/1",
            })
            connection.execute(m.matches.insert().values(
                id="match", job_id="job", profile_id="fixture",
                profile_version=self.profile_version, score=87, missing=[], components={},
            ))
        self.source = upsert_company_job_source(
            self.store, company_id="company", provider="rss", tenant_identifier="example",
            career_url=f"https://careers.{self.domain}/jobs",
            feed_url=f"https://careers.{self.domain}/jobs.xml",
            collection_strategy="RSS", confidence=0.90,
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.postings.insert().values(
                id="posting", job_id="job", source="company-feed:" + self.source["id"],
                source_job_id="REQ-1", source_url=f"https://careers.{self.domain}/jobs.xml",
                application_url=f"https://careers.{self.domain}/jobs/1",
                raw={}, fetched_at="2026-12-20T00:00:00Z",
            ))
        # Domain evidence is verified while no discovery request exists and no
        # VERIFIED_NAME alias has been recorded yet.
        record_company_domain(
            self.store, "company", self.domain, "VERIFIED_EXISTING_DOMAIN",
            ["synthetic verified employer domain"],
        )
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.store.engine.dispose)
        self.app = create_app(
            self.store, "http://127.0.0.1:1", self.root / "documents",
            operation_mode="PERSONAL",
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def _preview(self, job_id="job"):
        detail = self.client.get(f"/jobs/{job_id}", params={"profile_id": "fixture"})
        self.assertEqual(detail.status_code, 200, detail.text)
        return self.client.post(
            f"/profiles/fixture/jobs/{job_id}/cover-letter-preview",
            json={
                "expected_profile_version": self.profile_version,
                "expected_job_fingerprint": detail.json()["cover_letter_preview_fingerprint"],
                "style": "warm", "length": "concise",
            },
        )

    def _confirm(self, body, *, profile_id="fixture", job_id="job", headers=None):
        return self.client.post(
            f"/profiles/{profile_id}/jobs/{job_id}/company-name-confirmation",
            json=body, headers=headers or {},
        )

    def _verified_names(self):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.company_aliases.c.alias).where(
                m.company_aliases.c.company_id == "company",
                m.company_aliases.c.alias_type == "VERIFIED_NAME",
                m.company_aliases.c.verified.is_(True),
            )).scalars())

    def test_verified_domain_company_without_reviewable_request_can_confirm_exact_name(self):
        blocked = self._preview()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        self.assertEqual(self.store.count("company_discovery_requests"), 0)
        self.assertEqual(self._verified_names(), [])

        mismatch = self._confirm({"confirmed_company_name": "Example Systems Inc"})
        self.assertEqual(mismatch.status_code, 409, mismatch.text)
        self.assertEqual(
            mismatch.json()["detail"]["code"], "COMPANY_NAME_CONFIRMATION_REQUIRED",
        )
        self.assertEqual(self._verified_names(), [])

        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        payload = confirmed.json()
        self.assertEqual(payload["profile_id"], "fixture")
        self.assertEqual(payload["job_id"], "job")
        self.assertEqual(payload["company_id"], "company")
        self.assertEqual(payload["company_name"], self.company_name)
        self.assertTrue(payload["verified"])
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, "company"))
        self.assertEqual(self._verified_names(), [self.company_name])

        preview = self._preview()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(self.company_name, preview.json()["preview_text"])

        replayed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(replayed.status_code, 200, replayed.text)
        self.assertEqual(self._verified_names(), [self.company_name])

    def test_confirmation_route_authorizes_active_profile_and_job_ownership(self):
        before = self._verified_names()
        missing_profile = self._confirm(
            {"confirmed_company_name": self.company_name}, profile_id="missing",
        )
        self.assertEqual(missing_profile.status_code, 404, missing_profile.text)
        wrong_header = self._confirm(
            {"confirmed_company_name": self.company_name},
            headers={"X-Profile-ID": "other"},
        )
        self.assertEqual(wrong_header.status_code, 404, wrong_header.text)
        other_profile = self._confirm(
            {"confirmed_company_name": self.company_name}, profile_id="other",
        )
        self.assertEqual(other_profile.status_code, 404, other_profile.text)
        missing_job = self._confirm(
            {"confirmed_company_name": self.company_name}, job_id="missing",
        )
        self.assertEqual(missing_job.status_code, 404, missing_job.text)
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(m.matches.c.id == "match"))
        unmatched_job = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(unmatched_job.status_code, 404, unmatched_job.text)
        self.assertEqual(self._verified_names(), before)
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, "company"))

    def test_owned_application_authorizes_confirmation_without_a_current_match(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(m.matches.c.id == "match"))
            connection.execute(m.applications.insert().values(
                id="application", job_id="job", route_id="route", profile_id="fixture",
                profile_version=self.profile_version, state="PREPARED", target="REAL",
                fact_ids=[], trace=[], document_version=1, confirmation=None,
                created_at="2026-12-24T00:00:00+00:00", submitted_at=None,
            ))
        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertTrue(confirmed.json()["verified"])
        preview = self._preview()
        self.assertEqual(preview.status_code, 200, preview.text)

    def test_confirmation_requires_verified_domain_evidence(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "company",
            ))
        rejected = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(
            rejected.json()["detail"]["code"],
            "COMPANY_NAME_CONFIRMATION_DOMAIN_UNVERIFIED",
        )
        self.assertEqual(self._verified_names(), [])
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, "company"))

    def test_confirmation_accepts_wholly_non_latin_and_mixed_current_names(self):
        for index, name in enumerate(("株式会社テスト", "Example Systems Inc. 株式会社")):
            with self.subTest(name=name):
                with self.store.engine.begin() as connection:
                    connection.execute(m.companies.update().where(
                        m.companies.c.id == "company").values(name=name))
                confirmed = self._confirm({"confirmed_company_name": name})
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                self.assertTrue(confirmed.json()["verified"])
                preview = self._preview()
                self.assertEqual(preview.status_code, 200, preview.text)
                self.assertIn(name, preview.json()["preview_text"])


if __name__ == "__main__":
    unittest.main()
