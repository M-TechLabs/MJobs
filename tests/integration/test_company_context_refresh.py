"""Generated company-intelligence refresh revisions stay isolated and fail closed."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.exc import IntegrityError

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import company_context_refresh as refresh
from services.company_discovery.company_context import (
    list_company_contexts,
    review_company_context,
    save_company_context,
)
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.sources import upsert_company_job_source
from services.documents.cover_letter import _approved_company_context


PROFILE = {
    "id": "fixture", "name": "Alex Fixture", "email": "alex@example.test",
    "facts": [
        {"id": "python", "text": "Python", "kind": "skill",
         "source": "fictional-test-profile", "verified": True,
         "user_approved": True, "confidence": 100},
        {"id": "pending", "text": "Pending private fact", "kind": "skill",
         "source": "fictional-test-profile", "verified": False,
         "user_approved": False, "confidence": 100},
        {"id": "unapproved", "text": "Unapproved verified fact", "kind": "skill",
         "source": "fictional-test-profile", "verified": True,
         "user_approved": False, "confidence": 100},
    ],
}
SNAPSHOT_KEYS = {
    "schema_version", "source_url", "final_url", "status_code",
    "content_type", "response_sha256", "fetched_at", "text_length",
    "text_excerpt",
}


def _digest(value):
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")).hexdigest()


class CompanyContextRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-company-refresh-")
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'refresh.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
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
        self.user_context = save_company_context(
            self.store, self.source["id"],
            text="User-provided synthetic company context.",
            source_url="https://careers.acme.example/about",
            request_id="user-context-preserved",
        )
        self.user_context = review_company_context(
            self.store, self.user_context["id"], approved=True,
            content_sha256=self.user_context["content_sha256"],
        )

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _client(self, page="Acme builds regional infrastructure.", *, error=None):
        class Client:
            def __init__(self):
                self.requested = []

            def get(self, url):
                self.requested.append(url)
                if error is not None:
                    raise error
                request = httpx.Request("GET", url)
                return httpx.Response(
                    200, text=page, headers={"content-type": "text/html; charset=utf-8"},
                    request=request,
                )
        return Client()

    def _summarize(self, *, summary="Acme builds regional infrastructure.",
                   signals=None, called=None):
        def summarize(payload):
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(
                set(payload["approved_profile"]),
                {"profile_id", "profile_version", "approved_facts"},
            )
            self.assertEqual(payload["approved_profile"]["profile_id"], "fixture")
            self.assertEqual(
                payload["approved_profile"]["profile_version"], self.profile_version,
            )
            facts = payload["approved_profile"]["approved_facts"]
            self.assertEqual([fact["fact_id"] for fact in facts], ["python"])
            self.assertNotIn("email", json.dumps(payload))
            self.assertNotIn("Pending private fact", json.dumps(payload))
            snapshot = payload["source"]["source_snapshot"]
            self.assertEqual(set(snapshot), SNAPSHOT_KEYS)
            self.assertEqual(
                payload["source"]["source_snapshot_sha256"], _digest(snapshot),
            )
            self.assertIn(
                "Acme builds regional infrastructure",
                snapshot["text_excerpt"],
            )
            if called is not None:
                called.append(payload)
            return json.dumps({
                "company_name": "Acme",
                "industry": "Regional infrastructure",
                "summary": summary,
                "key_signals": signals or ["Regional infrastructure"],
            })
        return summarize

    def _rows(self, store=None):
        store = store or self.store
        result = {}
        with store.engine.connect() as connection:
            for table in sorted(m.metadata.sorted_tables, key=lambda item: item.name):
                order = table.c.id if "id" in table.c else next(iter(table.columns))
                result[table.name] = [
                    dict(row) for row in connection.execute(
                        select(table).order_by(order)).mappings()
                ]
        return result

    def _revision_row(self, revision_id, store=None):
        store = store or self.store
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision_id,
            )).mappings().one())

    @staticmethod
    def _bounded_transport(pages, requests):
        def fetch(client, url, deadline):
            request = httpx.Request("GET", url)
            requests.append((request.url.host, request.url.path))
            body = pages.get(request.url.path)
            if body is None:
                raise AssertionError(f"unexpected synthetic fetch path: {request.url.path}")
            return httpx.Response(
                200, text=body,
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return fetch

    def test_failed_fetch_invalid_summary_and_stale_revision_leave_exact_rows(self):
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="refresh-accepted-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        accepted = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertEqual(accepted["review_state"], "APPROVED")
        self.assertTrue(accepted["user_approved"])
        baseline = self._rows()

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_FETCH_FAILED"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=1,
                request_id="refresh-fetch-failure",
                source_url="https://careers.acme.example/about",
                summarize=self._summarize(),
                client=self._client(error=PublicFetchError("HTTP_STATUS_ERROR")),
            )
        self.assertEqual(self._rows(), baseline)

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=1,
                request_id="refresh-invalid-summary",
                source_url="https://careers.acme.example/about",
                summarize=lambda payload: {"company_name": "Acme"},
                client=self._client(),
            )
        self.assertEqual(self._rows(), baseline)

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_REVISION_STALE"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="refresh-stale-revision",
                source_url="https://careers.acme.example/about",
                summarize=self._summarize(), client=self._client(),
            )
        self.assertEqual(self._rows(), baseline)

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_PROFILE_STALE"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version="stale-profile-version",
                expected_revision=1, request_id="refresh-stale-profile",
                source_url="https://careers.acme.example/about",
                summarize=self._summarize(), client=self._client(),
            )
        self.assertEqual(self._rows(), baseline)

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            self.assertEqual(self._rows(reopened), baseline)
            history = refresh.list_generated_company_contexts(
                reopened, self.source["id"], profile_id="fixture",
            )
            self.assertEqual([row["revision"] for row in history], [1])
            self.assertEqual(history[0]["id"], first["id"])
            self.assertEqual(history[0]["review_state"], "APPROVED")
            self.assertTrue(history[0]["user_reviewed"])
            self.assertTrue(history[0]["user_approved"])
            self.assertEqual(history[0]["content_sha256"], first["content_sha256"])
            self.assertEqual(
                history[0]["source_snapshot_sha256"], first["source_snapshot_sha256"],
            )
            self.assertEqual(
                refresh.approved_generated_company_context(
                    reopened, self.source["id"], "fixture",
                )["id"],
                first["id"],
            )
            user_rows = list_company_contexts(reopened, self.source["id"])
            self.assertEqual([row["id"] for row in user_rows], [self.user_context["id"]])
            self.assertEqual(user_rows[0]["content_origin"], "USER_PROVIDED")
            self.assertTrue(user_rows[0]["user_approved"])
            self.assertEqual(
                self._revision_row(first["id"], reopened), baseline[
                    "company_intelligence_revisions"][0],
            )
        finally:
            reopened.engine.dispose()

    def test_successful_refresh_stays_unapproved_and_preserves_history_and_fences(self):
        requests = []
        called = []
        with patch.object(
            PublicCompanyClient, "_request_once",
            self._bounded_transport({
                "/robots.txt": "User-agent: *\nAllow: /",
                "/about": "Acme builds regional infrastructure.",
            }, requests),
        ), patch.object(PublicCompanyClient, "_wait"):
            first = refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="refresh-proposal-one",
                source_url="https://careers.acme.example/about",
                summarize=self._summarize(called=called),
            )
        self.assertEqual(
            requests,
            [("careers.acme.example", "/robots.txt"),
             ("careers.acme.example", "/about")],
        )
        self.assertEqual(first["content_origin"], "GENERATED")
        self.assertEqual(first["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(first["review_state"], "PENDING")
        self.assertFalse(first["user_reviewed"])
        self.assertFalse(first["user_approved"])
        self.assertIsNone(first["reviewed_at"])
        self.assertEqual(first["identity_status"], "VERIFIED")
        self.assertEqual(first["identity_status_recorded"], "VERIFIED")
        self.assertEqual(first["verified_domain"], "acme.example")
        self.assertEqual(first["source_identity_method"], "VERIFIED_EXISTING_DOMAIN")
        self.assertEqual(first["profile_version"], self.profile_version)
        self.assertTrue(first["profile_current"])
        self.assertEqual(first["approved_fact_ids"], ["python"])
        self.assertEqual(
            first["approved_facts_sha256"],
            _digest({
                "schema_version": 1,
                "profile_id": "fixture",
                "profile_version": self.profile_version,
                "approved_facts": called[0]["approved_profile"]["approved_facts"],
            }),
        )
        self.assertEqual(
            first["content_sha256"],
            hashlib.sha256(first["content"].encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            first["source_snapshot_sha256"], _digest(first["source_snapshot"]),
        )
        self.assertNotEqual(first["content_sha256"], first["source_snapshot_sha256"])
        self.assertEqual(set(first["source_snapshot"]), SNAPSHOT_KEYS)
        self.assertLessEqual(
            len(json.dumps(
                first["source_snapshot"], ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")),
            refresh.MAX_SOURCE_SNAPSHOT_BYTES,
        )
        self.assertIn(
            "Acme builds regional infrastructure.",
            first["source_snapshot"]["text_excerpt"],
        )
        self.assertFalse(first["replayed"])
        self.assertIsNone(
            refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            )
        )
        self.assertIsNone(_approved_company_context({
            "attributes": {"approved_company_context": first},
        }))
        self.assertEqual(
            _approved_company_context({
                "attributes": {"approved_company_context": self.user_context},
            })["id"],
            self.user_context["id"],
        )
        self.assertEqual(
            [row["id"] for row in list_company_contexts(self.store, self.source["id"])],
            [self.user_context["id"]],
        )
        self.assertEqual(self.store.count("company_intelligence_revisions"), 1)

        accepted = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertEqual(accepted["review_state"], "APPROVED")
        self.assertTrue(accepted["user_reviewed"])
        self.assertTrue(accepted["user_approved"])
        self.assertEqual(accepted["id"], first["id"])
        accepted_row = self._revision_row(first["id"])

        def must_not_run(payload):
            raise AssertionError("exact request replay must not fetch or summarize")

        replay = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="refresh-proposal-one",
            source_url="https://careers.acme.example/about",
            summarize=must_not_run,
            client=self._client(error=AssertionError("replay must not fetch")),
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(self.store.count("company_intelligence_revisions"), 1)
        self.assertEqual(self._revision_row(first["id"]), accepted_row)

        second = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=1,
            request_id="refresh-proposal-two",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                summary="Acme expands regional infrastructure.",
                signals=["Regional expansion"],
            ),
            client=self._client(),
        )
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["content_origin"], "GENERATED")
        self.assertEqual(second["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(second["review_state"], "PENDING")
        self.assertFalse(second["user_approved"])
        self.assertIsNone(second["reviewed_at"])
        self.assertEqual(self._revision_row(first["id"]), accepted_row)
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual([row["revision"] for row in history], [2, 1])
        self.assertEqual(
            [row["review_state"] for row in history], ["PENDING", "APPROVED"],
        )
        self.assertEqual(
            history[1]["content_sha256"], first["content_sha256"],
        )
        self.assertEqual(
            history[1]["source_snapshot_sha256"], first["source_snapshot_sha256"],
        )
        self.assertEqual(
            refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            )["id"],
            first["id"],
        )

        second_reviewed = refresh.review_generated_company_context(
            self.store, second["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=second["content_sha256"],
        )
        self.assertTrue(second_reviewed["user_approved"])
        self.assertEqual(
            refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            )["id"],
            second["id"],
        )

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            history = refresh.list_generated_company_contexts(
                reopened, self.source["id"], profile_id="fixture",
            )
            self.assertEqual([row["revision"] for row in history], [2, 1])
            self.assertEqual(
                self._revision_row(first["id"], reopened), accepted_row,
            )
            self.assertEqual(reopened.count("company_intelligence_revisions"), 2)
            user_rows = list_company_contexts(reopened, self.source["id"])
            self.assertEqual(len(user_rows), 1)
            self.assertEqual(user_rows[0]["id"], self.user_context["id"])
            self.assertEqual(
                user_rows[0]["content"], self.user_context["content"],
            )
        finally:
            reopened.engine.dispose()

    def test_stale_profile_during_generation_rejects_without_writing(self):
        def summarize_and_change_profile(payload):
            changed = dict(PROFILE)
            changed["name"] = "Alex Fixture Updated"
            self.store.save_profile(
                changed, expected_version=self.profile_version,
            )
            return json.dumps({
                "company_name": "Acme",
                "industry": "Regional infrastructure",
                "summary": "Acme builds regional infrastructure.",
                "key_signals": ["Regional infrastructure"],
            })

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_PROFILE_STALE"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="refresh-profile-race",
                source_url="https://careers.acme.example/about",
                summarize=summarize_and_change_profile,
                client=self._client(),
            )
        self.assertEqual(self.store.count("company_intelligence_revisions"), 0)
        self.assertEqual(
            [row["id"] for row in list_company_contexts(self.store, self.source["id"])],
            [self.user_context["id"]],
        )

    def test_unverified_source_is_rejected_without_fetch_or_revision(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "other", "name": "Other", "domain": "other.example",
            })
        other_source = upsert_company_job_source(
            self.store, company_id="other", provider="rss",
            tenant_identifier="other",
            career_url="https://careers.other.example/jobs",
            feed_url="https://careers.other.example/jobs.xml",
            collection_strategy="RSS", confidence=0.90,
        )
        baseline = self._rows()
        client = self._client()

        def must_not_summarize(payload):
            raise AssertionError("unverified source must not be summarized")

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SOURCE_UNVERIFIED"):
            refresh.refresh_company_context(
                self.store, other_source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="refresh-unverified-source",
                source_url="https://careers.other.example/about",
                summarize=must_not_summarize, client=client,
            )
        self.assertEqual(client.requested, [])
        self.assertEqual(self._rows(), baseline)

    def test_list_and_review_require_authorized_profile_and_source_scope(self):
        other_profile = dict(PROFILE)
        other_profile["id"] = "other"
        other_profile["name"] = "Other Fixture"
        other_profile["email"] = "other@example.test"
        self.store.save_profile(other_profile)
        other_source = upsert_company_job_source(
            self.store, company_id="acme", provider="rss",
            tenant_identifier="acme-other",
            career_url="https://careers.acme.example/other",
            feed_url="https://careers.acme.example/other.xml",
            collection_strategy="RSS", confidence=0.90,
        )
        pending = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="refresh-scope-refusal",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        self.assertEqual(pending["review_state"], "PENDING")
        baseline = self._rows()

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_PROFILE_REQUIRED"):
            refresh.list_generated_company_contexts(
                self.store, self.source["id"], profile_id="",
            )
        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SOURCE_REQUIRED"):
            refresh.list_generated_company_contexts(
                self.store, "", profile_id="fixture",
            )
        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_PROFILE_REQUIRED"):
            refresh.review_generated_company_context(
                self.store, pending["id"], profile_id="",
                company_source_id=self.source["id"], approved=True,
                content_sha256=pending["content_sha256"],
            )
        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SOURCE_REQUIRED"):
            refresh.review_generated_company_context(
                self.store, pending["id"], profile_id="fixture",
                company_source_id="", approved=True,
                content_sha256=pending["content_sha256"],
            )

        for approved in (True, False):
            for profile_id, source_id in (
                ("other", self.source["id"]),
                ("fixture", other_source["id"]),
                ("other", other_source["id"]),
            ):
                with self.subTest(approved=approved, profile_id=profile_id,
                                  source_id=source_id):
                    with self.assertRaisesRegex(
                        ValueError, "COMPANY_CONTEXT_REVISION_NOT_FOUND",
                    ):
                        refresh.review_generated_company_context(
                            self.store, pending["id"], profile_id=profile_id,
                            company_source_id=source_id, approved=approved,
                            content_sha256=pending["content_sha256"],
                        )
                    self.assertEqual(
                        refresh.list_generated_company_contexts(
                            self.store, source_id, profile_id=profile_id,
                        ),
                        [],
                    )
                    self.assertEqual(self._rows(), baseline)

        owned = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual([row["id"] for row in owned], [pending["id"]])
        self.assertEqual(owned[0]["review_state"], "PENDING")
        self.assertFalse(owned[0]["user_approved"])
        accepted = refresh.review_generated_company_context(
            self.store, pending["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=pending["content_sha256"],
        )
        self.assertEqual(accepted["review_state"], "APPROVED")
        self.assertTrue(accepted["user_reviewed"])
        self.assertTrue(accepted["user_approved"])
        self.assertEqual(
            self._revision_row(pending["id"])["review_state"], "APPROVED",
        )
        self.assertEqual(
            refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            )["id"],
            pending["id"],
        )


class CompanyContextRefreshMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def _seed_old_database(self, engine):
        with engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="legacy-company", name="Legacy Employer",
                domain="legacy.example",
            ))
            connection.execute(m.company_sources.insert().values(
                id="legacy-source", company_id="legacy-company",
                provider="rss", tenant="legacy",
                endpoint="https://careers.legacy.example/jobs",
                discovered_automatically=False,
                career_url="https://careers.legacy.example/jobs",
                collection_strategy="RSS", confidence=0.90,
                enabled=True, priority="NORMAL",
            ))
            content = "Legacy user-provided company context."
            connection.execute(m.company_contexts.insert().values(
                id="legacy-context", company_id="legacy-company",
                company_source_id="legacy-source", version=1,
                request_id="legacy-context-request", content=content,
                content_origin="USER_PROVIDED", content_status="UNVERIFIED",
                content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                source_url="https://careers.legacy.example/about",
                source_host="careers.legacy.example",
                verified_domain="legacy.example",
                source_identity_method="VERIFIED_EXISTING_DOMAIN",
                identity_status="VERIFIED", user_reviewed=True,
                user_approved=True, reviewed_at="2026-12-15T00:00:00+00:00",
                created_at="2026-12-15T00:00:00+00:00",
            ))

    def test_upgrade_from_previous_head_preserves_old_rows_and_schema(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-company-refresh-migration-") as directory:
            url = f"sqlite:///{(Path(directory) / 'upgrade.db').as_posix()}"
            config = self._config(url)
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "20261216ri01")
                self._seed_old_database(engine)
                with engine.connect() as connection:
                    before = [
                        dict(row) for row in connection.execute(
                            select(m.company_contexts)).mappings()
                    ]
                self.assertEqual(len(before), 1)

                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "head")

                database = inspect(engine)
                self.assertIn(
                    "company_intelligence_revisions", database.get_table_names(),
                )
                self.assertEqual(
                    [column.name for column in m.company_intelligence_revisions.columns],
                    [column["name"] for column in database.get_columns(
                        "company_intelligence_revisions")],
                )
                actual_columns = {
                    column["name"]: column for column in database.get_columns(
                        "company_intelligence_revisions")
                }
                for column in m.company_intelligence_revisions.columns:
                    actual = actual_columns[column.name]
                    self.assertEqual(actual["nullable"], column.nullable, column.name)
                self.assertEqual(
                    {constraint.name for constraint in m.company_intelligence_revisions.constraints
                     if constraint.__class__.__name__ == "UniqueConstraint"},
                    {constraint["name"] for constraint in database.get_unique_constraints(
                        "company_intelligence_revisions")},
                )
                self.assertEqual(
                    {constraint.name for constraint in m.company_intelligence_revisions.constraints
                     if constraint.name and not (
                         constraint.__class__.__name__ == "UniqueConstraint")},
                    {constraint["name"] for constraint in database.get_check_constraints(
                        "company_intelligence_revisions") if constraint["name"]},
                )
                self.assertEqual(
                    {foreign_key.target_fullname
                     for column in m.company_intelligence_revisions.columns
                     for foreign_key in column.foreign_keys},
                    {foreign_key["referred_table"] + "." + foreign_key["referred_columns"][0]
                     for foreign_key in database.get_foreign_keys(
                         "company_intelligence_revisions")},
                )
                with engine.connect() as connection:
                    after = [
                        dict(row) for row in connection.execute(
                            select(m.company_contexts)).mappings()
                    ]
                    self.assertEqual(after, before)
                    self.assertEqual(connection.execute(
                        select(m.company_intelligence_revisions)).all(), [],
                    )
                new_row = {
                    "id": "legacy-generated", "company_id": "legacy-company",
                    "company_source_id": "legacy-source",
                    "profile_id": "legacy-profile", "profile_version": "v1",
                    "revision": 1, "request_id": "legacy-generated-request",
                    "content": "{}", "content_origin": "GENERATED",
                    "content_status": "SOURCE_GROUNDED",
                    "content_sha256": "b" * 64,
                    "source_url": "https://careers.legacy.example/about",
                    "source_host": "careers.legacy.example",
                    "verified_domain": "legacy.example",
                    "source_identity_method": "VERIFIED_EXISTING_DOMAIN",
                    "identity_status": "VERIFIED",
                    "source_snapshot": {"schema_version": 1},
                    "source_snapshot_sha256": "c" * 64,
                    "approved_fact_ids": [], "approved_facts_sha256": "d" * 64,
                    "review_state": "PENDING", "reviewed_at": None,
                    "created_at": "2026-12-16T00:00:00+00:00",
                }
                with engine.begin() as connection:
                    connection.execute(m.profiles.insert().values(
                        id="legacy-profile", name="Legacy Profile",
                        email="legacy@example.test", version="v1",
                    ))
                with self.assertRaises(IntegrityError):
                    with engine.begin() as connection:
                        connection.execute(m.company_contexts.insert().values(
                            id="generated-in-user-table",
                            company_id="legacy-company",
                            company_source_id="legacy-source",
                            version=2, request_id="generated-in-user-table-request",
                            content="Generated text",
                            content_origin="GENERATED",
                            content_status="SOURCE_GROUNDED",
                            content_sha256="e" * 64,
                            source_url="https://careers.legacy.example/about",
                            source_host="careers.legacy.example",
                            verified_domain="legacy.example",
                            source_identity_method="VERIFIED_EXISTING_DOMAIN",
                            identity_status="VERIFIED",
                            created_at="2026-12-16T00:00:00+00:00",
                        ))
                with engine.begin() as connection:
                    connection.execute(m.company_intelligence_revisions.insert().values(
                        new_row,
                    ))
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "Refusing to discard generated company intelligence revisions",
                    ):
                        command.downgrade(config, "20261216ri01")
                with engine.connect() as connection:
                    self.assertEqual(
                        connection.execute(select(
                            m.company_intelligence_revisions.c.id)).scalar_one(),
                        "legacy-generated",
                    )
                with engine.begin() as connection:
                    connection.execute(delete(m.company_intelligence_revisions))
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.downgrade(config, "20261216ri01")
                self.assertNotIn(
                    "company_intelligence_revisions",
                    inspect(engine).get_table_names(),
                )
                with engine.connect() as connection:
                    self.assertEqual(
                        [dict(row) for row in connection.execute(
                            select(m.company_contexts)).mappings()],
                        before,
                    )
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
