"""Production exact-name confirmation route across job sources and identities."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store, upsert
from services.company_discovery.company_context import company_identity_verified
from services.company_discovery.domains import record_company_domain
from services.company_discovery.resolution import resolve_company
from services.company_discovery.sources import upsert_company_job_source
from services.data_export import export_profile_backup, export_profile_json
from services.discovery.manual_capture import capture_manual_job
from services.discovery.sources.collect import collect_source, configure_source
from services.documents.generate import prepare
from services.documents.history import application_documents
from services.profile_restore import build_restore_plan, preview_profile_restore
from tests.integration.test_spine import PROFILE


class CompanyNameConfirmationApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-company-name-confirmation-")
        self.root = Path(self.directory.name)
        self.docs = self.root / "documents"
        self.store = Store(f"sqlite:///{(self.root / 'confirmation.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile_version = self.store.save_profile(copy.deepcopy(PROFILE))
        self.other_version = self.store.save_profile({
            **PROFILE, "id": "other", "name": "Other Fixture",
            "email": "other@example.test",
        })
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
        # Verified domain evidence exists while no discovery request or
        # profile-bound confirmation exists yet.
        record_company_domain(
            self.store, "company", self.domain, "VERIFIED_EXISTING_DOMAIN",
            ["synthetic verified employer domain"],
        )
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.store.engine.dispose)
        self.app = create_app(
            self.store, "http://127.0.0.1:1", self.docs, operation_mode="PERSONAL",
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def _preview(self, job_id="job", profile_id="fixture"):
        detail = self.client.get(f"/jobs/{job_id}", params={"profile_id": profile_id})
        self.assertEqual(detail.status_code, 200, detail.text)
        version = self.profile_version if profile_id == "fixture" else self.other_version
        return self.client.post(
            f"/profiles/{profile_id}/jobs/{job_id}/cover-letter-preview",
            json={
                "expected_profile_version": version,
                "expected_job_fingerprint": detail.json()["cover_letter_preview_fingerprint"],
                "style": "warm", "length": "concise",
            },
        )

    def _confirm(self, body, *, profile_id="fixture", job_id="job", headers=None):
        return self.client.post(
            f"/profiles/{profile_id}/jobs/{job_id}/company-name-confirmation",
            json=body, headers=headers or {},
        )

    def _verified_names(self, company_id="company"):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.company_aliases.c.alias).where(
                m.company_aliases.c.company_id == company_id,
                m.company_aliases.c.alias_type == "VERIFIED_NAME",
                m.company_aliases.c.verified.is_(True),
            )).scalars())

    def _confirmations(self, company_id="company"):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.company_name_confirmations).where(
                m.company_name_confirmations.c.company_id == company_id,
            )).mappings())

    def _prepared_kinds(self, job_id="job", profile_id="fixture"):
        application_id = prepare(self.store, job_id, profile_id, self.docs)
        documents = application_documents(self.store, application_id, self.docs)
        latest = max(row["version"] for row in documents)
        return application_id, {
            row["kind"] for row in documents if row["version"] == latest
        }, documents

    def _seed_job(self, job_id, *, company_id="company", source="manual",
                  route_id=None, match_id=None, title="Second Platform Engineer"):
        route_id = route_id or f"route-{job_id}"
        match_id = match_id or f"match-{job_id}"
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id, "company_id": company_id, "requisition": f"REQ-{job_id}",
                "title": title,
                "description": ("Responsibilities:\nMaintain Python systems.\n"
                                "Requirements:\nPython"),
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {"skill_evidence": "structured_required_skills",
                               "required_skills": ["Python"]},
            })
            upsert(connection, m.routes, {
                "id": route_id, "job_id": job_id, "company_id": company_id,
                "provider": "manual", "tenant": "user-entry",
                "requisition": f"REQ-{job_id}",
                "url": f"https://manual.example/jobs/{job_id}",
            })
            connection.execute(m.matches.insert().values(
                id=match_id, job_id=job_id, profile_id="fixture",
                profile_version=self.profile_version, score=82, missing=[], components={},
            ))
            connection.execute(m.postings.insert().values(
                id=f"posting-{job_id}", job_id=job_id, source=source,
                source_job_id=f"REQ-{job_id}",
                source_url=f"https://manual.example/jobs/{job_id}",
                application_url=f"https://manual.example/apply/{job_id}",
                raw={}, fetched_at="2026-12-20T00:00:00Z",
            ))

    def test_verified_domain_company_without_reviewable_request_can_confirm_exact_name(self):
        blocked = self._preview()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        self.assertEqual(self.store.count("company_discovery_requests"), 0)
        self.assertEqual(self._verified_names(), [])
        self.assertEqual(self._confirmations(), [])

        mismatch = self._confirm({"confirmed_company_name": "Example Systems Inc"})
        self.assertEqual(mismatch.status_code, 409, mismatch.text)
        self.assertEqual(
            mismatch.json()["detail"]["code"], "COMPANY_NAME_CONFIRMATION_REQUIRED",
        )
        self.assertEqual(self._verified_names(), [])
        self.assertEqual(self._confirmations(), [])

        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        payload = confirmed.json()
        self.assertEqual(payload["profile_id"], "fixture")
        self.assertEqual(payload["job_id"], "job")
        self.assertEqual(payload["company_id"], "company")
        self.assertEqual(payload["company_name"], self.company_name)
        self.assertTrue(payload["verified"])
        with self.store.engine.connect() as connection:
            self.assertTrue(company_identity_verified(
                connection, "job", "company", "fixture"))
        self.assertEqual(self._verified_names(), [])
        rows = self._confirmations()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["profile_id"], rows[0]["company_id"],
                          rows[0]["company_name"], rows[0]["job_id"]),
                         ("fixture", "company", self.company_name, "job"))

        preview = self._preview()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(self.company_name, preview.json()["preview_text"])
        _, kinds, _ = self._prepared_kinds()
        self.assertEqual(kinds, {"resume", "cover-letter"})

        replayed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(replayed.status_code, 200, replayed.text)
        self.assertEqual(self._verified_names(), [])
        self.assertEqual(len(self._confirmations()), 1)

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
        self.assertEqual(self._confirmations(), [])
        with self.store.engine.connect() as connection:
            self.assertFalse(company_identity_verified(
                connection, "job", "company", "fixture"))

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

    def test_confirmation_requires_no_verified_domain_evidence(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "company",
            ))
        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        preview = self._preview()
        self.assertEqual(preview.status_code, 200, preview.text)
        _, kinds, _ = self._prepared_kinds()
        self.assertEqual(kinds, {"resume", "cover-letter"})

    def test_confirmation_accepts_wholly_non_latin_and_mixed_current_names(self):
        for name in ("株式会社テスト", "Example Systems Inc. 株式会社"):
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

    def test_punctuation_or_emoji_only_company_names_are_rejected_without_writes(self):
        for name in ("---", "...", "🚀🚀"):
            with self.subTest(name=name):
                with self.store.engine.begin() as connection:
                    connection.execute(m.companies.update().where(
                        m.companies.c.id == "company").values(name=name))
                rejected = self._confirm({"confirmed_company_name": name})
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(
                    rejected.json()["detail"]["code"],
                    "COMPANY_NAME_CONFIRMATION_NAME_INVALID",
                )
                self.assertEqual(self._confirmations(), [])
                self.assertEqual(self._verified_names(), [])
                with self.store.engine.connect() as connection:
                    self.assertFalse(company_identity_verified(
                connection, "job", "company", "fixture"))
                blocked = self._preview()
                self.assertEqual(blocked.status_code, 422, blocked.text)
                self.assertEqual(blocked.json()["detail"]["code"],
                                 "COVER_LETTER_COMPANY_UNVERIFIED")

    def test_confirmation_counts_for_all_jobs_of_the_confirmed_company(self):
        self._seed_job("job-two", source="manual")
        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        preview = self._preview(job_id="job-two")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(self.company_name, preview.json()["preview_text"])
        _, kinds, documents = self._prepared_kinds(job_id="job-two")
        self.assertEqual(kinds, {"resume", "cover-letter"})
        letter = next(row for row in documents if row["kind"] == "cover-letter")
        self.assertIn(self.company_name, letter["preview_text"])

    def test_confirmation_is_bound_to_profile_company_name_and_employer(self):
        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(self._preview().status_code, 200)

        # Another profile does not inherit this profile's confirmation.
        other_preview = self._preview(profile_id="other")
        self.assertEqual(other_preview.status_code, 422, other_preview.text)
        self.assertEqual(other_preview.json()["detail"]["code"],
                         "COVER_LETTER_COMPANY_UNVERIFIED")
        _, other_kinds, _ = self._prepared_kinds(profile_id="other")
        self.assertEqual(other_kinds, {"resume"})

        # Another company is not authorized by this company's confirmation.
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-b", "name": "Other Employer LLC", "domain": "",
            })
        self._seed_job("job-b", company_id="company-b")
        blocked_other_company = self._preview(job_id="job-b")
        self.assertEqual(blocked_other_company.status_code, 422,
                         blocked_other_company.text)
        self.assertEqual(blocked_other_company.json()["detail"]["code"],
                         "COVER_LETTER_COMPANY_UNVERIFIED")
        wrong_name = self._confirm(
            {"confirmed_company_name": self.company_name}, job_id="job-b",
        )
        self.assertEqual(wrong_name.status_code, 409, wrong_name.text)
        right_name = self._confirm(
            {"confirmed_company_name": "Other Employer LLC"}, job_id="job-b",
        )
        self.assertEqual(right_name.status_code, 200, right_name.text)
        self.assertEqual(self._preview(job_id="job-b").status_code, 200)

        # Renaming the company invalidates the old confirmation.
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.update().where(
                m.companies.c.id == "company").values(name="Renamed Systems LLC"))
        renamed = self._preview()
        self.assertEqual(renamed.status_code, 422, renamed.text)
        self.assertEqual(renamed.json()["detail"]["code"],
                         "COVER_LETTER_COMPANY_UNVERIFIED")
        _, kinds, _ = self._prepared_kinds()
        self.assertEqual(kinds, {"resume"})
        reconfirmed = self._confirm(
            {"confirmed_company_name": "Renamed Systems LLC"},
        )
        self.assertEqual(reconfirmed.status_code, 200, reconfirmed.text)
        self.assertEqual(self._preview().status_code, 200)

        # Reassigning the job to another employer invalidates the confirmation.
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-c", "name": "Unconfirmed Employer LLC", "domain": "",
            })
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == "job").values(company_id="company-c"))
            connection.execute(m.routes.update().where(
                m.routes.c.id == "route").values(company_id="company-c"))
        reassigned = self._preview()
        self.assertEqual(reassigned.status_code, 422, reassigned.text)
        self.assertEqual(reassigned.json()["detail"]["code"],
                         "COVER_LETTER_COMPANY_UNVERIFIED")
        _, reassigned_kinds, _ = self._prepared_kinds()
        self.assertEqual(reassigned_kinds, {"resume"})

    def test_old_global_verified_name_alias_is_not_reused_without_profile_confirmation(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_aliases.insert().values(
                id="legacy-alias", company_id="company", alias=self.company_name,
                normalized_alias="example systems", alias_type="VERIFIED_NAME",
                confidence=1.0, verified=True, source="USER_CONFIRMED_VERIFIED_DOMAIN",
                evidence=[], created_at="2026-12-01T00:00:00+00:00",
            ))
        self.assertEqual(self._confirmations(), [])
        blocked = self._preview()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        _, kinds, _ = self._prepared_kinds()
        self.assertEqual(kinds, {"resume"})
        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(self._preview().status_code, 200)

    def test_confirmation_does_not_change_company_resolution_for_anyone_else(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-b", "name": "Harbor Works", "domain": "harbor.example",
            })
        record_company_domain(
            self.store, "company-b", "harbor.example", "VERIFIED_EXISTING_DOMAIN",
            ["synthetic verified domain"],
        )
        candidate = {"company_name": self.company_name,
                     "company_website": "https://harbor.example"}
        before = resolve_company(self.store, dict(candidate))

        def global_rows():
            with self.store.engine.connect() as connection:
                return [
                    sorted(map(repr, connection.execute(select(table)).all()))
                    for table in (m.companies, m.company_aliases, m.company_domains,
                                  m.company_sources, m.postings, m.jobs)
                ]

        rows = global_rows()
        confirmed = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(global_rows(), rows)
        self.assertEqual(resolve_company(self.store, dict(candidate)), before)
        self.assertEqual(before["company_id"], "company-b")

    def test_backup_restore_keeps_confirmations_only_for_the_restored_profile(self):
        self.assertEqual(
            self._confirm({"confirmed_company_name": self.company_name}).status_code, 200)
        backup = json.loads(export_profile_json(self.store, "fixture"))
        self.assertEqual(
            [(row["company_id"], row["company_name"])
             for row in backup["confirmed_company_names"]],
            [("company", self.company_name)])
        self.assertEqual(
            json.loads(export_profile_json(self.store, "other"))["confirmed_company_names"], [])

        self.docs.mkdir(exist_ok=True)
        plan = build_restore_plan(backup, "restored")
        self.assertIn("COMPANY_NAME_CONFIRMATIONS_RESTORED",
                      preview_profile_restore(backup)["warnings"])
        apply_profile_restore(self.store, plan, self.docs, "restore-confirmations")
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.company_name_confirmations).where(
                m.company_name_confirmations.c.profile_id == "restored")).mappings().one()
            self.assertNotEqual(row["company_id"], "company")
            self.assertTrue(company_identity_verified(
                connection, row["job_id"], row["company_id"], "restored"))
            self.assertFalse(company_identity_verified(
                connection, row["job_id"], row["company_id"], "fixture"))
        again = json.loads(export_profile_json(self.store, "restored"))
        self.assertEqual(
            [item["company_name"] for item in again["confirmed_company_names"]],
            [self.company_name])

        # A confirmation that does not name the recovered company is dropped.
        forged = copy.deepcopy(backup)
        forged["confirmed_company_names"][0]["company_name"] = "Another Employer"
        self.assertEqual(
            build_restore_plan(forged, "forged")["history"]["confirmed_company_names"], [])
        # Backups written before this section existed stay restorable.
        legacy = copy.deepcopy(backup)
        del legacy["confirmed_company_names"]
        self.assertEqual(
            build_restore_plan(legacy, "legacy")["history"]["confirmed_company_names"], [])

    def test_renamed_company_confirmation_is_not_exported(self):
        self.assertEqual(
            self._confirm({"confirmed_company_name": self.company_name}).status_code, 200)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(m.companies.c.id == "company")
                               .values(name="Renamed Employer"))
        self.assertEqual(
            export_profile_backup(self.store, "fixture")["confirmed_company_names"], [])

    def test_real_lever_collector_posting_shape_unlocks_letter(self):
        identifier = "00000000-0000-0000-0000-000000000001"
        raw = {
            "id": identifier, "text": "Python Engineer",
            "description": "<h3>Responsibilities</h3><ul><li>Maintain Python services.</li></ul>",
            "lists": [{"text": "Requirements",
                       "content": "<li>Python and SQL experience.</li>"}],
            "categories": {"location": "Remote, United States",
                           "commitment": "Full-time"},
            "workplaceType": "remote",
            "hostedUrl": f"https://jobs.lever.co/example/{identifier}",
            "applyUrl": f"https://jobs.lever.co/example/{identifier}/apply",
        }
        source_id = configure_source(
            self.store, "global:example", provider="lever", jitter_seconds=0,
        )
        collect_source(
            self.store, source_id, "fixture",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[raw])),
        )
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == identifier)
        with self.store.engine.connect() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == job["id"])).mappings().one()
        self.assertEqual(posting["source"], "https://api.lever.co/v0/postings/example")
        self.assertEqual(self._preview(job["id"]).status_code, 422)

        confirmed = self._confirm(
            {"confirmed_company_name": job["company"]}, job_id=job["id"])
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        preview = self._preview(job["id"])
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(job["company"], preview.json()["preview_text"])
        _, kinds, documents = self._prepared_kinds(job_id=job["id"])
        self.assertEqual(kinds, {"resume", "cover-letter"})
        letter = next(row for row in documents if row["kind"] == "cover-letter")
        self.assertIsNone(letter["preview_error"])
        self.assertIn(job["company"], letter["preview_text"])

    def test_route_never_reports_success_when_identity_gate_would_still_fail(self):
        with patch(
            "services.company_discovery.company_context.company_identity_verified",
            return_value=False,
        ):
            response = self._confirm({"confirmed_company_name": self.company_name})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"],
                         "COMPANY_NAME_CONFIRMATION_NOT_VERIFIED")
        self.assertEqual(self._confirmations(), [])
        self.assertEqual(self._verified_names(), [])
        self.assertEqual(self._preview().status_code, 422)

    def test_real_greenhouse_collector_posting_shape_unlocks_letter(self):
        raw = {
            "id": 1234, "internal_job_id": 5678,
            "title": "Python Engineer",
            "location": {"name": "Remote - United States"},
            "content": (
                "&lt;h2&gt;Responsibilities&lt;/h2&gt;"
                "&lt;ul&gt;&lt;li&gt;Maintain Python services.&lt;/li&gt;"
                "&lt;li&gt;Build SQL reports.&lt;/li&gt;&lt;/ul&gt;"
                "&lt;p&gt;Python and SQL experience.&lt;/p&gt;"
            ),
            "updated_at": "2026-09-29T12:00:00Z",
            "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1234",
        }
        def transport(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [raw]})
            return httpx.Response(200, json={"name": "Example Public Employer"})

        source_id = configure_source(
            self.store, "example", provider="greenhouse", jitter_seconds=0,
        )
        collect_source(
            self.store, source_id, "fixture",
            transport=httpx.MockTransport(transport),
        )
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "1234")
        with self.store.engine.connect() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == job["id"])).mappings().one()
        self.assertEqual(posting["source"],
                         "https://boards-api.greenhouse.io/v1/boards/example/jobs")
        self.assertFalse(posting["source"].startswith("company-feed:"))
        self.assertEqual(self._preview(job["id"]).status_code, 422)

        confirmed = self._confirm(
            {"confirmed_company_name": job["company"]}, job_id=job["id"],
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        preview = self._preview(job["id"])
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(job["company"], preview.json()["preview_text"])
        _, kinds, documents = self._prepared_kinds(job_id=job["id"])
        self.assertEqual(kinds, {"resume", "cover-letter"})
        self.assertIn(job["company"], next(
            row for row in documents if row["kind"] == "cover-letter"
        )["preview_text"])

    def test_real_manual_capture_posting_shape_unlocks_letter_without_domain(self):
        captured = capture_manual_job(self.store, {
            "profile_id": "fixture",
            "request_id": "manual-confirm-job",
            "title": "Manual Platform Engineer",
            "company": "Manual Employer LLC",
            "description": ("Responsibilities:\nMaintain Python systems.\n"
                            "Requirements:\nPython"),
            "reference_url": "https://jobs.manual.example/role/1",
            "application_url": "https://apply.manual.example/role/1",
        })
        job = captured["job"]
        job_id = job["id"]
        with self.store.engine.connect() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == job_id)).mappings().one()
            company = connection.execute(select(m.companies).where(
                m.companies.c.id == job["company_id"])).mappings().one()
            domains = connection.execute(select(m.company_domains).where(
                m.company_domains.c.company_id == job["company_id"])).all()
        self.assertEqual(posting["source"], "manual")
        self.assertEqual(company["domain"], "")
        self.assertEqual(domains, [])
        self.assertEqual(self._preview(job_id).status_code, 422)

        confirmed = self._confirm(
            {"confirmed_company_name": "Manual Employer LLC"}, job_id=job_id,
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        preview = self._preview(job_id)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn("Manual Employer LLC", preview.json()["preview_text"])
        _, kinds, documents = self._prepared_kinds(job_id=job_id)
        self.assertEqual(kinds, {"resume", "cover-letter"})
        self.assertIn("Manual Employer LLC", next(
            row for row in documents if row["kind"] == "cover-letter"
        )["preview_text"])


class CompanyNameConfirmationMigrationTests(unittest.TestCase):
    def test_migration_adds_profile_scoped_confirmation_table_and_refuses_lossy_downgrade(self):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        with tempfile.TemporaryDirectory(prefix="mjobs-confirmation-migration-") as directory:
            url = f"sqlite:///{(Path(directory) / 'migration.db').as_posix()}"
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "head")
                inspector = inspect(engine)
                self.assertTrue(inspector.has_table("company_name_confirmations"))
                self.assertEqual(
                    {column["name"] for column in
                     inspector.get_columns("company_name_confirmations")},
                    set(m.company_name_confirmations.c.keys()),
                )
                with engine.begin() as connection:
                    connection.execute(m.profiles.insert().values(
                        id="profile-migration", name="Synthetic", email="synthetic@example.test",
                        version="profile-v1",
                    ))
                    connection.execute(m.companies.insert().values(
                        id="company-migration", name="Synthetic Co", domain="",
                    ))
                    connection.execute(m.company_name_confirmations.insert().values(
                        id="confirmation-migration", profile_id="profile-migration",
                        company_id="company-migration", company_name="Synthetic Co",
                        job_id="job-migration", created_at="2026-12-25T00:00:00Z",
                    ))
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    with self.assertRaises(RuntimeError):
                        command.downgrade(config, "20261224jd01")
                    with engine.begin() as connection:
                        connection.execute(m.company_name_confirmations.delete())
                    command.downgrade(config, "20261224jd01")
                self.assertFalse(
                    inspect(engine).has_table("company_name_confirmations"),
                )
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
