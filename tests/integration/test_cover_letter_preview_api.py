"""Profile/job-scoped, read-only cover-letter preview API contract."""
import copy
import tempfile
import unittest
from pathlib import Path

from apps.api.main import create_app
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.documents.cover_letter_preview import cover_letter_preview_fingerprint
from tests.integration.test_spine import PROFILE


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


if __name__ == "__main__":
    unittest.main()
