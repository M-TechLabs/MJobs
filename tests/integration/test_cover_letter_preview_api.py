"""Profile/job-scoped, read-only cover-letter preview API contract."""
import copy
import tempfile
import unittest
from pathlib import Path

import httpx

from apps.api.main import create_app
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.company_discovery.company_context_refresh import (
    refresh_company_context,
    review_generated_company_context,
)
from services.company_discovery.domains import confirm_company_name, record_company_domain
from services.company_discovery.aliases import record_company_alias
from services.company_discovery.sources import upsert_company_job_source
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import unverify_job_company, verify_job_company


class CoverLetterPreviewApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-cover-letter-preview-api-")
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'preview.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        # Discover only from the repository's synthetic local ATS, then close it.
        # Preview requests must work from saved snapshots and make no network calls.
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        verify_job_company(self.store, self.job)
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.profile = self.store.profile("fixture")
        self.app = create_app(self.store, "http://127.0.0.1:1", self.root / "documents",
                              operation_mode="FIXTURE")
        self.client = TestClient(self.app)

    def tearDown(self):
        self.store.engine.dispose()
        self.temporary.cleanup()

    def _path(self, profile_id="fixture", job_id=None):
        return f"/profiles/{profile_id}/jobs/{job_id or self.job['id']}/cover-letter-preview"

    def _request(self, **overrides):
        value = {
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
            "style": "warm",
            "length": "concise",
        }
        value.update(overrides)
        return self._post_readonly(self._path(), value)

    def _post_readonly(self, path, body):
        writes = []

        def detect_write(_connection, _cursor, statement, _parameters, _context, _many):
            verb = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
            if verb in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}:
                writes.append(verb)

        event.listen(self.store.engine, "before_cursor_execute", detect_write)
        try:
            response = self.client.post(path, json=body)
        finally:
            event.remove(self.store.engine, "before_cursor_execute", detect_write)
        self.assertEqual(writes, [], f"preview endpoint attempted database writes: {writes}")
        return response

    def _table_count(self, table):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(table)).scalar_one()

    def _write_counts(self):
        return tuple(self._table_count(table) for table in (m.applications, m.documents, m.audit))

    def _rename_company(self, company_name):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(name=company_name))
        self.job = next(row for row in self.store.jobs("fixture")
                        if row["id"] == self.job["id"])

    def _confirm_profile_name(self, company_name):
        return confirm_company_name(
            self.store, self.job["company_id"], company_name,
            profile_id="fixture", job_id=self.job["id"],
        )

    def _reviewed_feed_context(self, content, request_id):
        domain = "fixture-company.example"
        career_url = f"https://careers.{domain}/jobs"
        feed_url = f"https://careers.{domain}/jobs.xml"
        source = upsert_company_job_source(
            self.store, company_id=self.job["company_id"], provider="rss",
            tenant_identifier="preview-fixture", career_url=career_url,
            feed_url=feed_url, collection_strategy="RSS", confidence=0.90,
        )
        record_company_domain(
            self.store, self.job["company_id"], domain,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic local preview fixture"],
            confirmed_company_name=self.job["company"],
        )
        with self.store.engine.begin() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job["id"]
            )).mappings().one()
            connection.execute(update(m.postings).where(
                m.postings.c.id == posting["id"]
            ).values(source="company-feed:" + source["id"], source_url=feed_url))
        saved = self.client.post(f"/company-sources/{source['id']}/contexts", json={
            "text": content,
            "source_url": f"https://careers.{domain}/about/company",
            "request_id": request_id,
        })
        self.assertEqual(saved.status_code, 201, saved.text)
        context = saved.json()
        reviewed = self.client.post(
            f"/company-sources/{source['id']}/contexts/{context['id']}/review",
            json={"approved": True, "content_sha256": context["content_sha256"]},
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertTrue(reviewed.json()["user_reviewed"])
        self.assertTrue(reviewed.json()["user_approved"])
        return source, context, domain

    def _approved_generated_feed_context(self):
        domain = "fixture-company.example"
        career_url = f"https://careers.{domain}/jobs"
        feed_url = f"https://careers.{domain}/jobs.xml"
        source = upsert_company_job_source(
            self.store, company_id=self.job["company_id"], provider="rss",
            tenant_identifier="preview-generated-fixture", career_url=career_url,
            feed_url=feed_url, collection_strategy="RSS", confidence=0.90,
        )
        record_company_domain(
            self.store, self.job["company_id"], domain,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic local generated preview fixture"],
            confirmed_company_name=self.job["company"],
        )
        with self.store.engine.begin() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job["id"]
            )).mappings().one()
            connection.execute(update(m.postings).where(
                m.postings.c.id == posting["id"]
            ).values(source="company-feed:" + source["id"], source_url=feed_url))

        class SyntheticClient:
            def get(self, url):
                request = httpx.Request("GET", url)
                return httpx.Response(
                    200, content=b"Example Systems builds regional infrastructure.",
                    headers={"content-type": "text/plain"}, request=request,
                )

        revision = refresh_company_context(
            self.store, source["id"], profile_id="fixture",
            expected_profile_version=self.profile["version"], expected_revision=0,
            request_id="preview-generated-context-v1",
            source_url=f"https://careers.{domain}/about",
            summarize=lambda _evidence: {
                "company_name": self.job["company"],
                "industry": "Regional infrastructure",
                "summary": "Example Systems builds regional infrastructure.",
                "key_signals": ["Regional infrastructure"],
            },
            client=SyntheticClient(),
        )
        approved = review_generated_company_context(
            self.store, revision["id"], profile_id="fixture",
            company_source_id=source["id"], approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertTrue(approved["user_approved"])
        return source, approved, domain

    def test_preview_returns_scoped_snapshots_and_provenance_without_writes_or_network(self):
        before = self._write_counts()

        response = self._request()

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["profile_id"], "fixture")
        self.assertEqual(result["profile_version"], self.profile["version"])
        self.assertEqual(result["job_id"], self.job["id"])
        self.assertEqual(result["job_fingerprint"], cover_letter_preview_fingerprint(self.job))
        self.assertIn("Application for", result["preview_text"])
        self.assertEqual(result["style"], "warm")
        self.assertEqual(result["length"], "concise")
        self.assertTrue(result["source_facts"])
        for fact in result["source_facts"]:
            self.assertTrue(fact["fact_id"])
            self.assertTrue(fact["source"])
            self.assertTrue(fact["verified"])
            self.assertTrue(fact["user_approved"])
            self.assertRegex(fact["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(fact["matched_terms"])
        self.assertTrue(result["job_evidence"]["skills"])
        self.assertTrue(result["job_evidence"]["responsibilities"])
        self.assertTrue(result["job_evidence"]["skill_source"])
        self.assertTrue(result["job_evidence"]["responsibility_source"])
        self.assertTrue(result["read_only"])
        self.assertFalse(result["document_created"])
        self.assertIsNone(result["company_context"])
        self.assertFalse(result["company_context_evidence"]["included"])
        self.assertEqual(result["company_context_evidence"]["status"], "OMITTED_UNVERIFIED")
        self.assertIn("USER_PROVIDED / CONTENT UNVERIFIED", result["company_context_caveat"])
        self.assertEqual(self._write_counts(), before)

    def test_unverified_company_blocks_preview_and_approval_with_stable_reason(self):
        self.application_id = prepare(self.store, self.job["id"], "fixture", self.root / "documents")
        unverify_job_company(self.store, self.job)
        before = self.store.count("applications"), self.store.count("documents")
        response = self.client.post(self._path(), json={
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
            "style": "warm", "length": "concise",
        })
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        # Approval rebuilds the same gated preview before any write.
        approval = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/cover-letter-reviews",
            json={
                "expected_profile_version": self.profile["version"],
                "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
                "expected_base_document_version": 1,
                "preview_sha256": "0" * 64, "request_id": "unverified-approval",
                "style": "warm", "length": "concise",
            },
        )
        self.assertEqual(approval.status_code, 422, approval.text)
        self.assertEqual(approval.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        self.assertEqual((self.store.count("applications"), self.store.count("documents")), before)

    def test_verified_noncurrent_alias_cannot_launder_a_renamed_company(self):
        company_id = self.job["company_id"]
        record_company_alias(
            self.store, company_id, "Later Employer", alias_type="BRAND",
            verified=True, source="OFFICIAL_CAREER_PAGE", evidence=["synthetic alias evidence"],
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(m.companies.c.id == company_id)
                               .values(name="Later Employer"))
        self.job = next(row for row in self.store.jobs("fixture") if row["id"] == self.job["id"])

        preview = self.client.post(self._path(), json={
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
            "style": "warm", "length": "concise",
        })
        self.assertEqual(preview.status_code, 422, preview.text)
        self.assertEqual(preview.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")

        application_id = prepare(self.store, self.job["id"], "fixture", self.root / "documents")
        with self.store.engine.connect() as connection:
            document_kinds = set(connection.execute(select(m.documents.c.kind).where(
                m.documents.c.application_id == application_id)).scalars())
            prepared = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            ).order_by(m.audit.c.timestamp.desc())).scalars().first()
        self.assertEqual(document_kinds, {"resume"})
        self.assertEqual(prepared["omitted_documents"][0]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")

        approval = self.client.post(
            f"/profiles/fixture/applications/{application_id}/cover-letter-reviews",
            json={
                "expected_profile_version": self.profile["version"],
                "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
                "expected_base_document_version": 1,
                "preview_sha256": "0" * 64, "request_id": "alias-laundered-approval",
                "style": "warm", "length": "concise",
            },
        )
        self.assertEqual(approval.status_code, 422, approval.text)
        self.assertEqual(approval.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")

    def test_suffix_only_rename_does_not_keep_verified_name(self):
        company_id = self.job["company_id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(m.companies.c.id == company_id)
                               .values(name="Example Systems LLC"))
        self.job = next(row for row in self.store.jobs("fixture")
                        if row["id"] == self.job["id"])
        from services.company_discovery.company_context import company_name_verified
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, company_id))
        preview = self._request()
        self.assertEqual(preview.status_code, 422, preview.text)
        self.assertEqual(preview.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        application_id = prepare(self.store, self.job["id"], "fixture", self.root / "documents")
        with self.store.engine.connect() as connection:
            kinds = set(connection.execute(select(m.documents.c.kind).where(
                m.documents.c.application_id == application_id)).scalars())
        self.assertEqual(kinds, {"resume"})

    def test_unicode_suffix_rename_does_not_keep_verified_name(self):
        company_id = self.job["company_id"]
        renamed = "Example Systems Inc. 株式会社"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(m.companies.c.id == company_id)
                               .values(name=renamed))
        self.job = next(row for row in self.store.jobs("fixture")
                        if row["id"] == self.job["id"])
        from services.company_discovery.company_context import company_name_verified
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, company_id))
        preview = self._request()
        self.assertEqual(preview.status_code, 422, preview.text)
        self.assertEqual(preview.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        application_id = prepare(self.store, self.job["id"], "fixture", self.root / "documents")
        with self.store.engine.connect() as connection:
            kinds = set(connection.execute(select(m.documents.c.kind).where(
                m.documents.c.application_id == application_id)).scalars())
        self.assertEqual(kinds, {"resume"})

    def test_wholly_non_latin_company_name_can_be_confirmed_and_previewed(self):
        company_id = self.job["company_id"]
        company_name = "株式会社テスト"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(m.companies.c.id == company_id)
                               .values(name=company_name))
        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic unicode identity confirmation"],
            confirmed_company_name=company_name,
        )
        self._confirm_profile_name(company_name)
        self.job = next(row for row in self.store.jobs("fixture")
                        if row["id"] == self.job["id"])
        from services.company_discovery.company_context import company_name_verified
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))
            normalized_alias = connection.execute(select(m.company_aliases.c.normalized_alias).where(
                m.company_aliases.c.company_id == company_id,
                m.company_aliases.c.alias_type == "VERIFIED_NAME",
                m.company_aliases.c.alias == company_name,
            )).scalar_one()
        self.assertTrue(normalized_alias)
        preview = self._request()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(company_name, preview.json()["preview_text"])

    def test_wholly_non_latin_old_confirmation_is_not_reused_for_a_renamed_variant(self):
        from services.company_discovery.company_context import company_name_verified
        company_id = self.job["company_id"]
        confirmed_name = "株式会社テスト"
        self._rename_company(confirmed_name)
        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic unicode identity confirmation"],
            confirmed_company_name=confirmed_name,
        )
        self._confirm_profile_name(confirmed_name)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))

        # Half-width katakana is NFKC-equivalent to the old confirmed name but
        # is a different spelling; the old confirmation must not unlock it.
        renamed = "ｶﾌﾞｼｷｶﾞｲｼｬﾃｽﾄ"
        self._rename_company(renamed)
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, company_id))
        blocked = self._request()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")

        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic exact re-confirmation"],
            confirmed_company_name=renamed,
        )
        self._confirm_profile_name(renamed)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))
        preview = self._request()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(renamed, preview.json()["preview_text"])

    def test_mixed_name_old_confirmation_is_not_reused_for_a_renamed_variant(self):
        from services.company_discovery.company_context import company_name_verified
        company_id = self.job["company_id"]
        confirmed_name = "Example Systems Inc. 株式会社"
        self._rename_company(confirmed_name)
        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic mixed-script identity confirmation"],
            confirmed_company_name=confirmed_name,
        )
        self._confirm_profile_name(confirmed_name)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))

        # Full-width Latin characters are NFKC-equivalent to the old confirmed
        # name but are a different spelling and must require fresh confirmation.
        renamed = "Ｅｘａｍｐｌｅ Ｓｙｓｔｅｍｓ Ｉｎｃ． 株式会社"
        self._rename_company(renamed)
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, company_id))
        blocked = self._request()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")

        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic exact re-confirmation"],
            confirmed_company_name=renamed,
        )
        self._confirm_profile_name(renamed)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))
        preview = self._request()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(renamed, preview.json()["preview_text"])

    def test_previously_confirmed_old_name_requires_fresh_confirmation(self):
        from services.company_discovery.company_context import company_name_verified
        company_id = self.job["company_id"]
        self.assertEqual(self.job["company"], "Example Systems Inc.")
        renamed = "Example Systems Inc"
        self._rename_company(renamed)
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, company_id))
        blocked = self._request()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        application_id = prepare(self.store, self.job["id"], "fixture", self.root / "documents")
        with self.store.engine.connect() as connection:
            kinds = set(connection.execute(select(m.documents.c.kind).where(
                m.documents.c.application_id == application_id)).scalars())
        self.assertEqual(kinds, {"resume"})

        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic exact re-confirmation"],
            confirmed_company_name=renamed,
        )
        self._confirm_profile_name(renamed)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))
        preview = self._request()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(renamed, preview.json()["preview_text"])

    def test_new_confirmation_retires_an_old_confirmed_name(self):
        from services.company_discovery.company_context import company_name_verified
        company_id = self.job["company_id"]
        old_name = self.job["company"]
        new_name = "Northwind Systems GmbH"
        self._rename_company(new_name)
        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic fresh identity confirmation"],
            confirmed_company_name=new_name,
        )
        self._confirm_profile_name(new_name)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))
            retired = connection.execute(select(
                m.company_aliases.c.alias,
                m.company_aliases.c.alias_type,
                m.company_aliases.c.verified,
            ).where(
                m.company_aliases.c.company_id == company_id,
                m.company_aliases.c.alias == old_name,
            )).one()
        self.assertEqual(tuple(retired), (old_name, "FORMER", False))

        # Reverting to the old spelling must not silently reuse the retired
        # confirmation; the user has to confirm the current name again.
        self._rename_company(old_name)
        with self.store.engine.connect() as connection:
            self.assertFalse(company_name_verified(connection, company_id))
        blocked = self._request()
        self.assertEqual(blocked.status_code, 422, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "COVER_LETTER_COMPANY_UNVERIFIED")
        record_company_domain(
            self.store, company_id, "fixture-company.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic re-confirmation after revert"],
            confirmed_company_name=old_name,
        )
        self._confirm_profile_name(old_name)
        with self.store.engine.connect() as connection:
            self.assertTrue(company_name_verified(connection, company_id))
        preview = self._request()
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn(old_name, preview.json()["preview_text"])

    def test_stale_profile_or_job_snapshot_is_rejected_with_stable_conflict(self):
        before = self._write_counts()
        stale_profile = self._request(expected_profile_version="a" * 64)
        stale_job = self._request(expected_job_fingerprint="b" * 64)

        self.assertEqual(stale_profile.status_code, 409)
        self.assertEqual(stale_profile.json()["detail"]["code"], "COVER_LETTER_PREVIEW_PROFILE_STALE")
        self.assertEqual(stale_job.status_code, 409)
        self.assertEqual(stale_job.json()["detail"]["code"], "COVER_LETTER_PREVIEW_JOB_STALE")
        self.assertEqual(self._write_counts(), before)

    def test_missing_profile_or_job_is_not_disclosed_as_a_preview(self):
        body = {
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": cover_letter_preview_fingerprint(self.job),
            "style": "professional", "length": "normal",
        }
        before = self._write_counts()
        missing_profile = self._post_readonly(self._path(profile_id="missing-profile"), body)
        missing_job = self._post_readonly(self._path(job_id="missing-job"), body)

        self.assertEqual(missing_profile.status_code, 404)
        self.assertEqual(missing_job.status_code, 404)
        self.assertEqual(self._write_counts(), before)

    def test_missing_approved_matching_facts_fail_without_creating_documents(self):
        profile = copy.deepcopy(PROFILE)
        profile["facts"] = [{
            "id": "pending-unrelated", "kind": "skill", "text": "Unrelated pending skill",
            "source": "synthetic fixture", "verified": False, "user_approved": False,
            "confidence": 20,
        }]
        self.store.save_profile(profile)
        self.profile = self.store.profile("fixture")
        before = self._write_counts()

        response = self._request()

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "COVER_LETTER_RELEVANT_FACTS_MISSING")
        self.assertEqual(self._write_counts(), before)

    def test_malformed_cached_job_context_is_ignored_without_writes(self):
        attributes = dict(self.job.get("attributes") or {})
        attributes["approved_company_context"] = {
            "content_origin": "USER_PROVIDED", "user_approved": True,
            "content": "forged synthetic context",
        }
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == self.job["id"]).values(
                attributes=attributes,
            ))
        public_job = self.client.get(f"/jobs/{self.job['id']}")
        self.assertEqual(public_job.status_code, 200, public_job.text)
        self.assertNotIn("approved_company_context", public_job.json().get("attributes", {}))
        before = self._write_counts()

        response = self._request()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()["company_context"])
        self.assertNotIn("forged synthetic context", response.json()["preview_text"])
        self.assertEqual(self._write_counts(), before)

    def test_reviewed_context_from_exact_company_feed_is_bound_to_job_preview_read_only(self):
        content = "Fixture Systems maintains regional infrastructure services."
        source, context, domain = self._reviewed_feed_context(
            content, "preview-reviewed-context-v1",
        )
        self.assertEqual(context["company_source_id"], source["id"])
        self.assertEqual(context["identity_status"], "VERIFIED")

        attributes = dict(self.job.get("attributes") or {})
        attributes["approved_company_context"] = {
            "content": "FORGED CACHE TEXT MUST NOT WIN",
            "user_approved": True,
        }
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == self.job["id"]).values(
                attributes=attributes,
            ))

        job_response = self.client.get(f"/jobs/{self.job['id']}")
        self.assertEqual(job_response.status_code, 200, job_response.text)
        self.assertNotIn("approved_company_context", job_response.json().get("attributes", {}))
        fingerprint = job_response.json()["cover_letter_preview_fingerprint"]
        before = self._write_counts()
        response = self._post_readonly(self._path(), {
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": fingerprint,
            "style": "warm", "length": "concise",
        })

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["job_fingerprint"], fingerprint)
        self.assertEqual(result["company_context"]["content_origin"], "USER_PROVIDED")
        self.assertEqual(result["company_context"]["content_status"], "UNVERIFIED")
        self.assertEqual(result["company_context"]["source_url"],
                         f"https://careers.{domain}/about/company")
        self.assertEqual(result["company_context"]["verified_domain"], domain)
        self.assertEqual(result["company_context"]["source_identity_method"],
                         "VERIFIED_EXISTING_DOMAIN")
        self.assertEqual(result["company_context"]["content_sha256"], context["content_sha256"])
        self.assertIn("USER_PROVIDED / CONTENT UNVERIFIED", result["company_context"]["caveat"])
        self.assertIn("SOURCE IDENTITY VERIFIED", result["preview_text"])
        self.assertIn(content, result["preview_text"])
        self.assertNotIn("FORGED CACHE TEXT MUST NOT WIN", result["preview_text"])
        self.assertTrue(result["company_context_evidence"]["included"])
        self.assertTrue(result["read_only"])
        self.assertFalse(result["document_created"])
        self.assertEqual(self._write_counts(), before)

        # A newly saved, unreviewed version invalidates the old approved snapshot.
        newer = self.client.post(f"/company-sources/{source['id']}/contexts", json={
            "text": "A newer synthetic context awaits review.",
            "source_url": f"https://careers.{domain}/about/company",
            "request_id": "preview-reviewed-context-v2",
        })
        self.assertEqual(newer.status_code, 201, newer.text)
        refreshed = self.client.get(f"/jobs/{self.job['id']}")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertNotEqual(refreshed.json()["cover_letter_preview_fingerprint"], fingerprint)
        fresh_preview = self._post_readonly(self._path(), {
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": refreshed.json()["cover_letter_preview_fingerprint"],
            "style": "warm", "length": "concise",
        })
        self.assertEqual(fresh_preview.status_code, 200, fresh_preview.text)
        self.assertIsNone(fresh_preview.json()["company_context"])
        self.assertFalse(fresh_preview.json()["company_context_evidence"]["included"])
        stale_before = self._write_counts()
        stale = self._post_readonly(self._path(), {
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": fingerprint,
            "style": "warm", "length": "concise",
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["code"], "COVER_LETTER_PREVIEW_JOB_STALE")
        self.assertEqual(self._write_counts(), stale_before)

    def test_invalid_style_or_length_is_rejected_before_preview(self):
        for overrides in ({"style": "overjoyed"}, {"length": "unbounded"}):
            with self.subTest(overrides=overrides):
                response = self._request(**overrides)
                self.assertEqual(response.status_code, 422)

    def test_approved_generated_context_preview_metadata_and_evidence_stay_consistent(self):
        source, revision, domain = self._approved_generated_feed_context()
        job_response = self.client.get(
            f"/jobs/{self.job['id']}", params={"profile_id": "fixture"},
        )
        self.assertEqual(job_response.status_code, 200, job_response.text)
        fingerprint = job_response.json()["cover_letter_preview_fingerprint"]
        before = self._write_counts()

        response = self._post_readonly(self._path(), {
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": fingerprint,
            "style": "warm", "length": "concise",
        })

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        expected_body = (
            "Example Systems builds regional infrastructure. "
            "Industry: Regional infrastructure Key signals: Regional infrastructure"
        )
        self.assertEqual(result["job_fingerprint"], fingerprint)
        self.assertIn("AI-GENERATED; SOURCE-GROUNDED", result["preview_text"])
        self.assertIn(expected_body, result["preview_text"])
        self.assertIn(f"https://careers.{domain}/about", result["preview_text"])
        self.assertNotIn("USER_PROVIDED; CONTENT UNVERIFIED", result["preview_text"])
        company_context = result["company_context"]
        self.assertEqual(company_context["content_origin"], "GENERATED")
        self.assertEqual(company_context["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(company_context["revision"], 1)
        self.assertEqual(company_context["profile_id"], "fixture")
        self.assertEqual(company_context["source_snapshot_sha256"],
                         revision["source_snapshot_sha256"])
        self.assertEqual(company_context["content_sha256"], revision["content_sha256"])
        self.assertEqual(company_context["rendered_content"], expected_body)
        self.assertIn("AI-GENERATED / SOURCE-GROUNDED", company_context["caveat"])
        self.assertNotIn("USER_PROVIDED", company_context["caveat"])
        self.assertNotIn("version", company_context)
        evidence = result["company_context_evidence"]
        self.assertTrue(evidence["included"])
        self.assertEqual(evidence["status"], "GENERATED_CONTENT_SOURCE_GROUNDED")
        self.assertEqual(evidence["content_origin"], "GENERATED")
        self.assertEqual(evidence["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(evidence["revision"], 1)
        self.assertEqual(evidence["profile_id"], "fixture")
        self.assertEqual(evidence["content_sha256"], revision["content_sha256"])
        self.assertEqual(evidence["source_snapshot_sha256"],
                         revision["source_snapshot_sha256"])
        self.assertEqual(evidence["caveat"], company_context["caveat"])
        self.assertEqual(result["company_context_caveat"], company_context["caveat"])
        self.assertNotIn("version", evidence)
        self.assertEqual(self._write_counts(), before)

        other = copy.deepcopy(PROFILE)
        other["id"] = "other"
        other["name"] = "Other Fixture"
        other["email"] = "other@example.test"
        self.store.save_profile(other)
        confirm_company_name(
            self.store, self.job["company_id"], self.job["company"],
            profile_id="other", job_id=self.job["id"],
        )
        before_other = self._write_counts()
        other_job = self.client.get(
            f"/jobs/{self.job['id']}", params={"profile_id": "other"},
        )
        self.assertEqual(other_job.status_code, 200, other_job.text)
        other_fingerprint = other_job.json()["cover_letter_preview_fingerprint"]
        self.assertNotEqual(other_fingerprint, fingerprint)
        other_profile = self.store.profile("other")
        other_preview = self._post_readonly(self._path(profile_id="other"), {
            "expected_profile_version": other_profile["version"],
            "expected_job_fingerprint": other_fingerprint,
            "style": "warm", "length": "concise",
        })
        self.assertEqual(other_preview.status_code, 200, other_preview.text)
        other_result = other_preview.json()
        self.assertIsNone(other_result["company_context"])
        self.assertFalse(other_result["company_context_evidence"]["included"])
        self.assertEqual(other_result["company_context_evidence"]["status"],
                         "OMITTED_UNVERIFIED")
        self.assertNotIn("AI-GENERATED", other_result["preview_text"])
        self.assertEqual(self._write_counts(), before_other)

if __name__ == "__main__":
    unittest.main()
