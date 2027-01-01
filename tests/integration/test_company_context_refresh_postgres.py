"""Persisted generated company context and revision fences on disposable PostgreSQL."""
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text, update

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import company_context_refresh as refresh
from services.company_discovery.aliases import record_company_alias
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")

PROFILE = {
    "id": "fixture", "name": "Alex Fixture", "email": "alex@example.test",
    "facts": [
        {"id": "python", "text": "Python", "kind": "skill",
         "source": "fictional-test-profile", "verified": True,
         "user_approved": True, "confidence": 100},
        {"id": "unapproved", "text": "Unapproved verified fact",
         "kind": "skill", "source": "fictional-test-profile",
         "verified": True, "user_approved": False, "confidence": 100},
    ],
}


@unittest.skipUnless(POSTGRES_URL, "Set MJOBS_TEST_POSTGRES_URL to a disposable loopback mjobs_test database")
class CompanyContextRefreshPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "mjobs_company_context_" + uuid4().hex
        self.admin = create_engine(url)
        self.addCleanup(self.cleanup_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        scoped = url.update_query_dict({
            "options": "-csearch_path=" + self.schema + " -clock_timeout=5000 -cstatement_timeout=30000",
        })
        self.database_url = scoped.render_as_string(hide_password=False)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(Config("alembic.ini"), "head")
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.profile_version = self.store.save_profile(PROFILE)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "acme", "name": "Acme", "domain": "acme.example",
            })
        record_company_domain(
            self.store, "acme", "acme.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic verified record"],
        )
        self.source = upsert_company_job_source(
            self.store, company_id="acme", provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/jobs",
            feed_url="https://careers.acme.example/jobs.xml",
            collection_strategy="RSS", confidence=0.90,
        )

    def cleanup_schema(self):
        try:
            with self.admin.begin() as connection:
                connection.execute(text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'))
        finally:
            self.admin.dispose()

    def _client(self, page="Acme builds regional infrastructure."):
        class Client:
            def get(self, url):
                request = httpx.Request("GET", url)
                return httpx.Response(
                    200, text=page,
                    headers={"content-type": "text/html; charset=utf-8"},
                    request=request,
                )
        return Client()

    @staticmethod
    def _summary(company_name="Acme",
                 summary="Acme builds regional infrastructure."):
        return json.dumps({
            "company_name": company_name,
            "industry": "Regional infrastructure",
            "summary": summary,
            "key_signals": ["Regional infrastructure"],
        })

    def _revision_rows(self, store=None):
        store = store or self.store
        with store.engine.connect() as connection:
            return [
                dict(row) for row in connection.execute(
                    select(m.company_intelligence_revisions).order_by(
                        m.company_intelligence_revisions.c.revision,
                        m.company_intelligence_revisions.c.id,
                    )).mappings()
            ]

    def test_persisted_revision_review_restore_and_readback_after_reopen(self):
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="pg-refresh-one",
            source_url="https://careers.acme.example/about",
            summarize=lambda _payload: self._summary(),
            client=self._client(),
        )
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["review_state"], "PENDING")
        self.assertEqual(first["content_integrity"], "VALID")
        self.assertEqual(first["source_snapshot_integrity"], "VALID")
        self.assertEqual(first["source_support"], "SUPPORTED")
        self.assertTrue(first["company_name_bound"])
        self.assertTrue(first["profile_current"])
        approved = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertTrue(approved["user_approved"])
        self.assertEqual(approved["review_state"], "APPROVED")
        restored = refresh.restore_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"],
            expected_profile_version=self.profile_version,
            request_id="pg-restore-one",
        )
        self.assertEqual(restored["revision"], 2)
        self.assertEqual(restored["review_state"], "PENDING")
        self.assertFalse(restored["user_approved"])
        self.assertEqual(restored["content_sha256"], first["content_sha256"])
        self.assertEqual(
            restored["source_snapshot_sha256"], first["source_snapshot_sha256"],
        )
        baseline = self._revision_rows()
        replayed = refresh.restore_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"],
            expected_profile_version=self.profile_version,
            request_id="pg-restore-one",
        )
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["id"], restored["id"])
        self.assertEqual(self._revision_rows(), baseline)

        self.store.engine.dispose()
        reopened = Store(self.database_url)
        self.addCleanup(reopened.engine.dispose)
        history = refresh.list_generated_company_contexts(
            reopened, self.source["id"], profile_id="fixture",
        )
        self.assertEqual([row["revision"] for row in history], [2, 1])
        self.assertEqual(
            [row["content_sha256"] for row in history],
            [first["content_sha256"], first["content_sha256"]],
        )
        for row in history:
            self.assertEqual(row["profile_version"], self.profile_version)
            self.assertEqual(row["content_integrity"], "VALID")
            self.assertEqual(row["source_snapshot_integrity"], "VALID")
            self.assertEqual(row["source_support"], "SUPPORTED")
            self.assertTrue(row["company_name_bound"])
            self.assertTrue(row["profile_current"])
        self.assertEqual(history[0]["review_state"], "PENDING")
        self.assertEqual(history[1]["review_state"], "APPROVED")
        self.assertFalse(history[0]["user_approved"])
        self.assertTrue(history[1]["user_approved"])
        persisted_approved = refresh.approved_generated_company_context(
            reopened, self.source["id"], "fixture",
        )
        self.assertIsNotNone(persisted_approved)
        self.assertEqual(persisted_approved["id"], first["id"])
        self.assertTrue(persisted_approved["user_approved"])

    def test_rename_during_generation_rejects_without_writing(self):
        baseline = self._revision_rows()

        def summarize_and_rename(_payload):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.companies).where(
                    m.companies.c.id == "acme",
                ).values(name="Globex Holdings"))
            return self._summary()

        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version,
                expected_revision=0, request_id="pg-refresh-rename-race",
                source_url="https://careers.acme.example/about",
                summarize=summarize_and_rename, client=self._client(),
            )
        self.assertEqual(self._revision_rows(), baseline)

    def test_shared_verified_alias_during_generation_rejects_without_writing(self):
        record_company_alias(
            self.store, "acme", "Acme Holdings", verified=True,
            source="synthetic verified alias",
        )
        page = "Acme Holdings builds regional infrastructure."
        baseline = self._revision_rows()

        def summarize_and_share_alias(_payload):
            with self.store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "other", "name": "Other", "domain": "other.example",
                })
            record_company_alias(
                self.store, "other", "Acme Holdings", verified=True,
                source="synthetic conflicting alias",
            )
            return self._summary("Acme Holdings", page)

        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version,
                expected_revision=0, request_id="pg-refresh-shared-alias-race",
                source_url="https://careers.acme.example/about",
                summarize=summarize_and_share_alias,
                client=self._client(page),
            )
        self.assertEqual(self._revision_rows(), baseline)

    def test_restore_replay_rejects_a_different_profile_version(self):
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="pg-restore-replay-version-one",
            source_url="https://careers.acme.example/about",
            summarize=lambda _payload: self._summary(),
            client=self._client(),
        )
        restored = refresh.restore_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"],
            expected_profile_version=self.profile_version,
            request_id="pg-restore-replay-version",
        )
        self.assertEqual(restored["profile_version"], self.profile_version)
        baseline = self._revision_rows()
        changed_version = self.store.save_profile(
            {**PROFILE, "name": "Alex Fixture Updated"},
            expected_version=self.profile_version,
        )
        self.assertNotEqual(changed_version, self.profile_version)
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_REQUEST_CONFLICT"):
            refresh.restore_generated_company_context(
                self.store, first["id"], profile_id="fixture",
                company_source_id=self.source["id"],
                expected_profile_version=changed_version,
                request_id="pg-restore-replay-version",
            )
        self.assertEqual(self._revision_rows(), baseline)


class CompanyContextRefreshPostgresFixtureSafetyTests(unittest.TestCase):
    def test_rejects_non_disposable_targets_before_connecting(self):
        for value in (
            "sqlite:///test.db",
            "postgresql://localhost/mjobs",
            "postgresql://remote.example/mjobs_test",
            "postgresql://localhost/mjobs_test?host=remote.example",
            "postgresql://localhost/mjobs_test?service=production",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _disposable_postgres_url(value)
        for host in ("localhost", "127.0.0.1", "[::1]"):
            self.assertEqual(_disposable_postgres_url(
                f"postgresql://{host}/mjobs_test_company_context").database,
                "mjobs_test_company_context")
