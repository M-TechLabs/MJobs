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
from sqlalchemy import create_engine, delete, inspect, select, update
from sqlalchemy.exc import IntegrityError

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery import company_context_refresh as refresh
from services.company_discovery.aliases import record_company_alias
from services.company_discovery.company_context import (
    approved_company_context_for_job,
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
STATEMENT_KEYS = {
    "statement_kind", "statement", "organization_name", "attribution",
    "canonical_url", "response_sha256", "statement_sha256",
}


def _jsonld_page(description, *, name="Acme",
                 url="https://careers.acme.example/about", body="Acme page"):
    organization = {
        "@type": "https://schema.org/Organization",
        "name": name,
        "url": url,
        "description": description,
    }
    payload = json.dumps(
        {"@context": "https://schema.org", "@graph": [organization]},
        ensure_ascii=False, separators=(",", ":"),
    )
    return (
        "<!doctype html><html><head>"
        '<script type="application/ld+json">' + payload + "</script>"
        "</head><body>" + body + "</body></html>"
    )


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
                   signals=None, called=None, expect_statement=False,
                   excerpt_text="Acme builds regional infrastructure"):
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
            self.assertEqual(
                set(snapshot),
                SNAPSHOT_KEYS | ({"employer_statement"} if expect_statement else set()),
            )
            self.assertEqual(
                payload["source"]["source_snapshot_sha256"], _digest(snapshot),
            )
            if expect_statement:
                self.assertIn("Acme", snapshot["text_excerpt"])
            else:
                self.assertIn(
                    excerpt_text,
                    snapshot["text_excerpt"],
                )
            if expect_statement:
                statement = snapshot["employer_statement"]
                self.assertEqual(set(statement), STATEMENT_KEYS)
                self.assertNotIn("verified", statement)
                self.assertNotIn("user_approved", statement)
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

    def _revision_rows(self):
        return [
            dict(row) for row in self._rows()["company_intelligence_revisions"]
        ]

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

    def test_unsupported_summary_claim_is_rejected_before_revision_persistence(self):
        before = self._rows()
        summarize = self._summarize(
            summary="Acme builds regional infrastructure. Acme leads Antarctic fusion.",
            signals=["Regional infrastructure", "Antarctic fusion"],
        )
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="unsupported-antarctic-fusion-probe",
                source_url="https://careers.acme.example/about",
                summarize=summarize, client=self._client(),
            )
        self.assertEqual(self._rows(), before)
        self.assertEqual(self.store.count("company_intelligence_revisions"), 0)

    def test_generated_name_of_another_employer_is_refused_before_persistence(self):
        before = self._rows()
        summarize = lambda payload: {
            "company_name": "Globex",
            "industry": "Regional infrastructure",
            "summary": "Acme builds regional infrastructure.",
            "key_signals": ["Regional infrastructure"],
        }
        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="other-employer-name-probe",
                source_url="https://careers.acme.example/about",
                summarize=summarize, client=self._client(),
            )
        self.assertEqual(self._rows(), before)
        self.assertEqual(self.store.count("company_intelligence_revisions"), 0)

    def test_summary_exact_source_quotes_pass_support_check(self):
        revision = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="supported-source-quotes",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        self.assertEqual(revision["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(self.store.count("company_intelligence_revisions"), 1)

    def test_missing_source_evidence_fails_closed(self):
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED"):
            refresh._summary_result({
                "company_name": "Acme",
                "industry": "Regional infrastructure",
                "summary": "Acme builds regional infrastructure.",
                "key_signals": ["Regional infrastructure"],
            }, {"text_excerpt": ""})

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
                signals=["Regional infrastructure"],
                excerpt_text="Acme expands regional infrastructure",
            ),
            client=self._client("Acme expands regional infrastructure."),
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

    def test_employer_statement_provenance_is_stored_grounded_and_preserved(self):
        page = _jsonld_page("Acme builds regional infrastructure.")
        called = []
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="statement-refresh-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(called=called, expect_statement=True),
            client=self._client(page),
        )
        statement = first["source_snapshot"]["employer_statement"]
        self.assertEqual(set(statement), STATEMENT_KEYS)
        self.assertEqual(statement, {
            "statement_kind": "ORGANIZATION_DESCRIPTION",
            "statement": "Acme builds regional infrastructure.",
            "organization_name": "Acme",
            "attribution": "EMPLOYER_STRUCTURED_PAGE_STATEMENT",
            "canonical_url": "https://careers.acme.example/about",
            "response_sha256": hashlib.sha256(page.encode("utf-8")).hexdigest(),
            "statement_sha256": hashlib.sha256(
                b"Acme builds regional infrastructure.").hexdigest(),
        })
        self.assertEqual(
            called[0]["source"]["source_snapshot"]["employer_statement"],
            statement,
        )
        self.assertEqual(
            called[0]["source"]["source_snapshot_sha256"],
            first["source_snapshot_sha256"],
        )
        self.assertEqual(
            first["source_snapshot_sha256"], _digest(first["source_snapshot"]),
        )
        base_snapshot = {
            key: value for key, value in first["source_snapshot"].items()
            if key != "employer_statement"
        }
        self.assertNotEqual(first["source_snapshot_sha256"], _digest(base_snapshot))
        self.assertEqual(first["source_snapshot_integrity"], "VALID")
        self.assertEqual(first["review_state"], "PENDING")
        self.assertFalse(first["user_approved"])

        accepted = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertTrue(accepted["user_approved"])
        self.assertEqual(
            accepted["source_snapshot"]["employer_statement"], statement,
        )
        accepted_row = self._revision_row(first["id"])
        second_page = _jsonld_page("Acme expands regional infrastructure.")
        second = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=1,
            request_id="statement-refresh-two",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                summary="Acme expands regional infrastructure.",
                expect_statement=True,
            ),
            client=self._client(second_page),
        )
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["review_state"], "PENDING")
        self.assertEqual(
            second["source_snapshot"]["employer_statement"]["statement"],
            "Acme expands regional infrastructure.",
        )
        self.assertEqual(self._revision_row(first["id"]), accepted_row)
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual([row["revision"] for row in history], [2, 1])
        self.assertEqual(
            history[0]["source_snapshot"]["employer_statement"]["statement"],
            "Acme expands regional infrastructure.",
        )
        self.assertEqual(
            history[1]["source_snapshot"]["employer_statement"], statement,
        )
        approved = refresh.approved_generated_company_context(
            self.store, self.source["id"], "fixture",
        )
        self.assertEqual(approved["id"], first["id"])
        self.assertEqual(approved["source_snapshot"]["employer_statement"], statement)
        self.assertEqual(
            [row["id"] for row in list_company_contexts(self.store, self.source["id"])],
            [self.user_context["id"]],
        )

    def test_failed_statement_extraction_preserves_approved_revision_and_rows(self):
        page = _jsonld_page("Acme builds regional infrastructure.")
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="statement-accepted",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(expect_statement=True),
            client=self._client(page),
        )
        accepted = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertTrue(accepted["user_approved"])
        baseline = self._rows()

        def must_not_summarize(payload):
            raise AssertionError("invalid structured evidence must not be summarized")

        for index, bad_page in enumerate((
            '<html><script type="application/ld+json">{broken</script></html>',
            _jsonld_page(
                "Acme builds regional infrastructure.",
                url="https://attacker.example.test/about",
            ),
        )):
            with self.subTest(index=index):
                with self.assertRaisesRegex(
                    ValueError, "COMPANY_CONTEXT_STATEMENT_INVALID",
                ):
                    refresh.refresh_company_context(
                        self.store, self.source["id"], profile_id="fixture",
                        expected_profile_version=self.profile_version,
                        expected_revision=1,
                        request_id=f"statement-invalid-{index}",
                        source_url="https://careers.acme.example/about",
                        summarize=must_not_summarize,
                        client=self._client(bad_page),
                    )
                self.assertEqual(self._rows(), baseline)
                self.assertEqual(
                    refresh.approved_generated_company_context(
                        self.store, self.source["id"], "fixture",
                    )["id"],
                    first["id"],
                )
                self.assertEqual(
                    self._revision_row(first["id"])["source_snapshot"],
                    baseline["company_intelligence_revisions"][0]["source_snapshot"],
                )

        with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=1,
                request_id="statement-invalid-summary",
                source_url="https://careers.acme.example/about",
                summarize=lambda payload: {"company_name": "Acme"},
                client=self._client(page),
            )
        self.assertEqual(self._rows(), baseline)
        self.assertEqual(
            [row["revision"] for row in refresh.list_generated_company_contexts(
                self.store, self.source["id"], profile_id="fixture",
            )],
            [1],
        )
        self.assertEqual(
            [row["id"] for row in list_company_contexts(self.store, self.source["id"])],
            [self.user_context["id"]],
        )

    def test_absent_statement_is_omitted_without_blocking_refresh(self):
        page = _jsonld_page(
            "Other Employer builds regional infrastructure.", name="Other Employer",
            body="<p>Acme builds regional infrastructure.</p>",
        )
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="statement-absent-script-quote",
                source_url="https://careers.acme.example/about",
                summarize=self._summarize(
                    summary="Other Employer builds regional infrastructure.",
                    excerpt_text="Other Employer",
                ),
                client=self._client(page),
            )
        self.assertEqual(self.store.count("company_intelligence_revisions"), 0)
        called = []
        revision = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="statement-absent",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                called=called, excerpt_text="Other Employer",
            ),
            client=self._client(page),
        )
        self.assertEqual(set(revision["source_snapshot"]), SNAPSHOT_KEYS)
        self.assertNotIn("employer_statement", revision["source_snapshot"])
        self.assertEqual(
            revision["source_snapshot_sha256"], _digest(revision["source_snapshot"]),
        )
        self.assertEqual(revision["source_snapshot_integrity"], "VALID")
        self.assertNotIn("employer_statement", called[0]["source"]["source_snapshot"])
        approved = refresh.review_generated_company_context(
            self.store, revision["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertTrue(approved["user_approved"])

    def test_saved_revision_without_source_support_cannot_be_approved_or_used(self):
        """A revision saved under the earlier substring rule must fail closed."""
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": "job-acme", "company_id": "acme", "requisition": "REQ-1",
                "title": "Systems Administrator", "description": "Synthetic.",
                "skills": ["Python"], "location": "Remote",
                "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.postings, {
                "id": "posting-acme", "job_id": "job-acme",
                "source": "company-feed:" + self.source["id"],
                "source_job_id": "REQ-1",
                "source_url": "https://careers.acme.example/jobs.xml",
                "application_url": "https://careers.acme.example/jobs/1",
                "raw": {"id": "REQ-1"}, "fetched_at": "2026-12-20T00:00:00Z",
            })

        def context_for_job():
            return approved_company_context_for_job(
                self.store, "job-acme", "acme", "fixture",
            )

        def overwrite_with_unsupported_claim():
            content = json.dumps({
                "company_name": "Acme", "industry": "Regional infra",
                "summary": "Acme builds regional infrastructure.",
                "key_signals": ["Regional infrastructure"],
            }, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            with self.store.engine.begin() as connection:
                connection.execute(m.company_intelligence_revisions.update().values(
                    content=content, content_sha256=digest,
                ))
            return digest

        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="legacy-unsupported",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        self.assertEqual(first["source_support"], "SUPPORTED")
        scope = {"profile_id": "fixture", "company_source_id": self.source["id"]}

        def assert_excluded():
            row = refresh.list_generated_company_contexts(
                self.store, self.source["id"], profile_id="fixture",
            )[0]
            self.assertEqual(row["content_integrity"], "VALID")
            self.assertEqual(row["source_snapshot_integrity"], "VALID")
            self.assertEqual(row["source_support"], "UNSUPPORTED")
            self.assertFalse(row["user_approved"])
            self.assertIsNone(refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            ))
            self.assertEqual(context_for_job()["content_origin"], "USER_PROVIDED")

        digest = overwrite_with_unsupported_claim()
        assert_excluded()
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED"):
            refresh.review_generated_company_context(
                self.store, first["id"], approved=True, content_sha256=digest, **scope,
            )
        self.assertEqual(self._revision_row(first["id"])["review_state"], "PENDING")

        # Already approved before the rule tightened: kept in history, unused.
        with self.store.engine.begin() as connection:
            connection.execute(m.company_intelligence_revisions.update().values(
                review_state="APPROVED", reviewed_at="2999-01-01T00:00:00Z",
            ))
        assert_excluded()

        # Rejection stays available for an unsupported pending proposal.
        with self.store.engine.begin() as connection:
            connection.execute(m.company_intelligence_revisions.update().values(
                review_state="PENDING", reviewed_at=None,
            ))
        rejected = refresh.review_generated_company_context(
            self.store, first["id"], approved=False, content_sha256=digest, **scope,
        )
        self.assertEqual(rejected["review_state"], "REJECTED")

    def test_statement_provenance_tampering_blocks_integrity_and_approval(self):
        page = _jsonld_page("Acme builds regional infrastructure.")
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="statement-tamper",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                expect_statement=True,
            ),
            client=self._client(page),
        )
        accepted = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertTrue(accepted["user_approved"])

        def tamper(snapshot):
            with self.store.engine.begin() as connection:
                connection.execute(m.company_intelligence_revisions.update().where(
                    m.company_intelligence_revisions.c.id == first["id"],
                ).values(
                    source_snapshot=snapshot,
                    source_snapshot_sha256=_digest(snapshot),
                ))

        def assert_blocked():
            history = refresh.list_generated_company_contexts(
                self.store, self.source["id"], profile_id="fixture",
            )
            self.assertEqual(history[0]["source_snapshot_integrity"], "MISMATCH")
            self.assertFalse(history[0]["user_approved"])
            self.assertIsNone(refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            ))
            with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_CONTENT_CHANGED",
            ):
                refresh.review_generated_company_context(
                    self.store, first["id"], profile_id="fixture",
                    company_source_id=self.source["id"], approved=True,
                    content_sha256=first["content_sha256"],
                )

        tampered_statement = json.loads(json.dumps(first["source_snapshot"]))
        tampered_statement["employer_statement"]["statement"] = "Forged claim."
        tamper(tampered_statement)
        assert_blocked()

        mismatched_source = json.loads(json.dumps(first["source_snapshot"]))
        mismatched_source["employer_statement"]["response_sha256"] = "f" * 64
        tamper(mismatched_source)
        assert_blocked()

        mismatched_origin = json.loads(json.dumps(first["source_snapshot"]))
        mismatched_origin["employer_statement"]["canonical_url"] = (
            "https://attacker.example.test/about"
        )
        tamper(mismatched_origin)
        assert_blocked()

        self.assertEqual(
            [row["id"] for row in list_company_contexts(self.store, self.source["id"])],
            [self.user_context["id"]],
        )

    def test_only_unique_verified_aliases_are_used_for_statement_attribution(self):
        record_company_alias(
            self.store, "acme", "Acme Holdings", verified=True,
            source="synthetic verified alias",
        )
        page = _jsonld_page(
            "Acme Holdings builds regional infrastructure.", name="Acme Holdings",
        )
        unique = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="statement-alias-unique",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                summary="Acme Holdings builds regional infrastructure.",
                signals=["Regional infrastructure"], expect_statement=True,
            ),
            client=self._client(page),
        )
        self.assertEqual(
            unique["source_snapshot"]["employer_statement"]["organization_name"],
            "Acme Holdings",
        )

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "other", "name": "Other", "domain": "other.example",
            })
        record_company_alias(
            self.store, "other", "Acme Holdings", verified=True,
            source="synthetic conflicting alias",
        )
        visible = "<p>Acme builds regional infrastructure.</p>"
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=1,
                request_id="statement-alias-shared-script-quote",
                source_url="https://careers.acme.example/about",
                summarize=self._summarize(
                    excerpt_text="Acme Holdings",
                    summary="Acme Holdings builds regional infrastructure.",
                ),
                client=self._client(page),
            )
        shared = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=1,
            request_id="statement-alias-shared",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                expect_statement=False, excerpt_text="Acme Holdings",
            ),
            client=self._client(_jsonld_page(
                "Acme Holdings builds regional infrastructure.",
                name="Acme Holdings", body=visible,
            )),
        )
        self.assertEqual(set(shared["source_snapshot"]), SNAPSHOT_KEYS)
        self.assertNotIn("employer_statement", shared["source_snapshot"])

        record_company_alias(
            self.store, "acme", "Acme Labs", verified=False,
            source="synthetic unverified alias",
        )
        unverified_page = _jsonld_page(
            "Acme Labs builds regional infrastructure.", name="Acme Labs",
            body=visible,
        )
        unverified = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=2,
            request_id="statement-alias-unverified",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                expect_statement=False, excerpt_text="Acme Labs",
            ),
            client=self._client(unverified_page),
        )
        self.assertEqual(set(unverified["source_snapshot"]), SNAPSHOT_KEYS)
        self.assertNotIn("employer_statement", unverified["source_snapshot"])

    def test_generated_summary_company_name_must_match_verified_company_identity(self):
        before = self._rows()
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="summary-forged-company-name",
                source_url="https://careers.acme.example/about",
                summarize=lambda _payload: json.dumps({
                    "company_name": "Forged Unrelated Corp",
                    "industry": "Regional infrastructure",
                    "summary": "Acme builds regional infrastructure.",
                    "key_signals": ["Regional infrastructure"],
                }),
                client=self._client(),
            )
        self.assertEqual(self._rows(), before)

        record_company_alias(
            self.store, "acme", "Acme Labs", verified=True,
            source="synthetic verified alias",
        )
        page = "Acme Labs builds regional infrastructure."
        alias_revision = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="summary-verified-company-alias",
            source_url="https://careers.acme.example/about",
            summarize=lambda _payload: json.dumps({
                "company_name": "Acme Labs",
                "industry": "Regional infrastructure",
                "summary": page,
                "key_signals": ["Regional infrastructure"],
            }),
            client=self._client(page),
        )
        self.assertEqual(alias_revision["revision"], 1)
        self.assertIn("Acme Labs", alias_revision["content"])

    def test_restore_appends_pending_revision_from_saved_snapshot_and_replays(self):
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="restore-source-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        first = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        second = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=1,
            request_id="restore-source-two",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                summary="Acme expands regional infrastructure.",
                excerpt_text="Acme expands regional infrastructure",
            ),
            client=self._client("Acme expands regional infrastructure."),
        )
        second = refresh.review_generated_company_context(
            self.store, second["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=second["content_sha256"],
        )
        baseline = self._revision_rows()

        with patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("restore must not fetch the source"),
        ):
            restored = refresh.restore_generated_company_context(
                self.store, first["id"], profile_id="fixture",
                company_source_id=self.source["id"],
                expected_profile_version=self.profile_version,
                request_id="restore-to-one",
            )
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["review_state"], "PENDING")
        self.assertFalse(restored["user_reviewed"])
        self.assertFalse(restored["user_approved"])
        self.assertIsNone(restored["reviewed_at"])
        self.assertFalse(restored["replayed"])
        self.assertEqual(restored["content"], first["content"])
        self.assertEqual(restored["content_sha256"], first["content_sha256"])
        self.assertEqual(restored["source_snapshot"], first["source_snapshot"])
        self.assertEqual(
            restored["source_snapshot_sha256"], first["source_snapshot_sha256"],
        )
        self.assertEqual(restored["approved_fact_ids"], ["python"])
        self.assertEqual(
            restored["approved_facts_sha256"], first["approved_facts_sha256"],
        )
        self.assertEqual(restored["profile_version"], self.profile_version)
        self.assertEqual(restored["identity_status"], "VERIFIED")
        self.assertTrue(restored["profile_current"])
        self.assertEqual(
            [row["id"] for row in self._revision_rows()],
            [first["id"], second["id"], restored["id"]],
        )
        self.assertEqual(
            self._revision_row(first["id"], store=None)["content"], first["content"],
        )
        self.assertEqual(
            refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            )["id"],
            second["id"],
        )
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual([row["revision"] for row in history], [3, 2, 1])
        self.assertEqual(
            [row["review_state"] for row in history],
            ["PENDING", "APPROVED", "APPROVED"],
        )

        replay = refresh.restore_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"],
            expected_profile_version=self.profile_version,
            request_id="restore-to-one",
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["id"], restored["id"])
        self.assertEqual(
            [row["id"] for row in self._revision_rows()],
            [row["id"] for row in baseline] + [restored["id"]],
        )
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_REQUEST_CONFLICT"):
            refresh.restore_generated_company_context(
                self.store, second["id"], profile_id="fixture",
                company_source_id=self.source["id"],
                expected_profile_version=self.profile_version,
                request_id="restore-to-one",
            )
        self.assertEqual(
            [row["id"] for row in self._revision_rows()],
            [row["id"] for row in baseline] + [restored["id"]],
        )

        accepted = refresh.review_generated_company_context(
            self.store, restored["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=restored["content_sha256"],
        )
        self.assertTrue(accepted["user_approved"])
        self.assertEqual(
            refresh.approved_generated_company_context(
                self.store, self.source["id"], "fixture",
            )["id"],
            restored["id"],
        )
        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            history = refresh.list_generated_company_contexts(
                reopened, self.source["id"], profile_id="fixture",
            )
            self.assertEqual([row["revision"] for row in history], [3, 2, 1])
            self.assertEqual(
                refresh.approved_generated_company_context(
                    reopened, self.source["id"], "fixture",
                )["id"],
                restored["id"],
            )
        finally:
            reopened.engine.dispose()

    def test_restore_rejects_invalid_scope_identity_facts_and_tampering(self):
        revision = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="restore-fences-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        baseline = self._revision_rows()

        def restore(*, revision_id=None, **overrides):
            arguments = {
                "profile_id": "fixture",
                "company_source_id": self.source["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "restore-fences-attempt",
            }
            arguments.update(overrides)
            return refresh.restore_generated_company_context(
                self.store, revision_id or revision["id"], **arguments,
            )

        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_REVISION_NOT_FOUND"):
            restore(revision_id="missing-revision")
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SOURCE_NOT_FOUND"):
            restore(company_source_id="missing-source")
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_REVISION_NOT_FOUND"):
            restore(profile_id="other")
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_REQUEST_ID_INVALID"):
            restore(request_id="invalid request id")
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_PROFILE_VERSION_INVALID"):
            restore(expected_profile_version="")
        self.assertEqual(self._revision_rows(), baseline)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_domains).where(
                m.company_domains.c.company_id == "acme",
                m.company_domains.c.domain == "acme.example",
            ).values(verified=False))
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SOURCE_UNVERIFIED"):
            restore(request_id="restore-fences-unverified")
        self.assertEqual(self._revision_rows(), baseline)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_domains).where(
                m.company_domains.c.company_id == "acme",
                m.company_domains.c.domain == "acme.example",
            ).values(verified=True))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision["id"],
            ).values(verified_domain="stale.example"))
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SOURCE_STALE"):
            restore(request_id="restore-fences-source-stale")
        self.assertEqual(
            self._revision_row(revision["id"])["verified_domain"],
            "stale.example",
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision["id"],
            ).values(verified_domain="acme.example"))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision["id"],
            ).values(content="Tampered generated content."))
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_CONTENT_CHANGED"):
            restore(request_id="restore-fences-content")
        self.assertEqual(self.store.count("company_intelligence_revisions"), 1)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision["id"],
            ).values(content=revision["content"]))
        self.assertEqual(self._revision_rows(), baseline)

        changed_version = self.store.save_profile({
            **PROFILE,
            "facts": [
                *PROFILE["facts"],
                {
                    "id": "rust", "text": "Rust", "kind": "skill",
                    "source": "fictional-test-profile", "verified": True,
                    "user_approved": True, "confidence": 100,
                },
            ],
        })
        self.assertNotEqual(changed_version, self.profile_version)
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_PROFILE_STALE"):
            restore(
                expected_profile_version=changed_version,
                request_id="restore-fences-facts",
            )
        self.assertEqual(self._revision_rows(), baseline)

    def test_restore_refuses_renamed_company_or_unsupported_source_summary(self):
        revision = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="restore-binding-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        approved = refresh.review_generated_company_context(
            self.store, revision["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertTrue(approved["user_approved"])
        self.assertTrue(approved["company_name_bound"])
        original_ids = [row["id"] for row in self._revision_rows()]

        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == "acme",
            ).values(name="Globex Holdings"))
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["company_name_bound"])
        self.assertFalse(history[0]["user_approved"])
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.restore_generated_company_context(
                self.store, revision["id"], profile_id="fixture",
                company_source_id=self.source["id"],
                expected_profile_version=self.profile_version,
                request_id="restore-renamed-target",
            )
        self.assertEqual([row["id"] for row in self._revision_rows()], original_ids)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == "acme",
            ).values(name="Acme"))
        unsupported_content = json.dumps({
            "company_name": "Acme",
            "industry": "Regional infra",
            "summary": "Acme builds regional infrastructure.",
            "key_signals": ["Regional infrastructure"],
        }, sort_keys=True, separators=(",", ":"))
        unsupported_digest = hashlib.sha256(
            unsupported_content.encode("utf-8")).hexdigest()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision["id"],
            ).values(
                content=unsupported_content,
                content_sha256=unsupported_digest,
            ))
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual(history[0]["source_support"], "UNSUPPORTED")
        self.assertFalse(history[0]["user_approved"])
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED"):
            refresh.restore_generated_company_context(
                self.store, revision["id"], profile_id="fixture",
                company_source_id=self.source["id"],
                expected_profile_version=self.profile_version,
                request_id="restore-unsupported-target",
            )
        self.assertEqual([row["id"] for row in self._revision_rows()], original_ids)

    def test_review_refuses_pending_revision_after_company_rename(self):
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="review-rename-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        accepted = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertTrue(accepted["user_approved"])
        pending = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=1,
            request_id="review-rename-two",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(
                summary="Acme expands regional infrastructure.",
                excerpt_text="Acme expands regional infrastructure",
            ),
            client=self._client("Acme expands regional infrastructure."),
        )
        self.assertEqual(pending["review_state"], "PENDING")
        baseline = self._revision_rows()

        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == "acme",
            ).values(name="Globex Holdings"))
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        pending_row = next(row for row in history if row["id"] == pending["id"])
        self.assertFalse(pending_row["company_name_bound"])
        self.assertFalse(pending_row["user_approved"])
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.review_generated_company_context(
                self.store, pending["id"], profile_id="fixture",
                company_source_id=self.source["id"], approved=True,
                content_sha256=pending["content_sha256"],
            )
        self.assertEqual(self._revision_rows(), baseline)

        rejected = refresh.review_generated_company_context(
            self.store, pending["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=False,
            content_sha256=pending["content_sha256"],
        )
        self.assertEqual(rejected["review_state"], "REJECTED")
        self.assertFalse(rejected["user_approved"])
        self.assertFalse(rejected["company_name_bound"])

    def test_shared_verified_alias_stops_company_name_binding_for_review_and_restore(self):
        record_company_alias(
            self.store, "acme", "Acme Holdings", verified=True,
            source="synthetic verified alias",
        )
        page = "Acme Holdings builds regional infrastructure."
        summarize = lambda _payload: json.dumps({
            "company_name": "Acme Holdings",
            "industry": "Regional infrastructure",
            "summary": page,
            "key_signals": ["Regional infrastructure"],
        })
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="shared-alias-one",
            source_url="https://careers.acme.example/about",
            summarize=summarize, client=self._client(page),
        )
        self.assertTrue(first["company_name_bound"])
        self.assertEqual(first["source_support"], "SUPPORTED")
        approved = refresh.review_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"], approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertTrue(approved["user_approved"])
        pending = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=1,
            request_id="shared-alias-two",
            source_url="https://careers.acme.example/about",
            summarize=summarize, client=self._client(page),
        )
        self.assertEqual(pending["review_state"], "PENDING")
        baseline = self._revision_rows()

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "other", "name": "Other", "domain": "other.example",
            })
        record_company_alias(
            self.store, "other", "Acme Holdings", verified=True,
            source="synthetic conflicting alias",
        )
        history = refresh.list_generated_company_contexts(
            self.store, self.source["id"], profile_id="fixture",
        )
        self.assertEqual(len(history), 2)
        for row in history:
            self.assertFalse(row["company_name_bound"])
            self.assertFalse(row["user_approved"])
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.review_generated_company_context(
                self.store, pending["id"], profile_id="fixture",
                company_source_id=self.source["id"], approved=True,
                content_sha256=pending["content_sha256"],
            )
        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.restore_generated_company_context(
                self.store, first["id"], profile_id="fixture",
                company_source_id=self.source["id"],
                expected_profile_version=self.profile_version,
                request_id="shared-alias-restore",
            )
        self.assertEqual(self._revision_rows(), baseline)

    def test_company_rename_during_generation_rejects_without_writing(self):
        baseline = self._revision_rows()

        def summarize_and_rename(_payload):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.companies).where(
                    m.companies.c.id == "acme",
                ).values(name="Globex Holdings"))
            return json.dumps({
                "company_name": "Acme",
                "industry": "Regional infrastructure",
                "summary": "Acme builds regional infrastructure.",
                "key_signals": ["Regional infrastructure"],
            })

        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="refresh-rename-race",
                source_url="https://careers.acme.example/about",
                summarize=summarize_and_rename,
                client=self._client(),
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
            return json.dumps({
                "company_name": "Acme Holdings",
                "industry": "Regional infrastructure",
                "summary": page,
                "key_signals": ["Regional infrastructure"],
            })

        with self.assertRaisesRegex(
                ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
            refresh.refresh_company_context(
                self.store, self.source["id"], profile_id="fixture",
                expected_profile_version=self.profile_version, expected_revision=0,
                request_id="refresh-shared-alias-race",
                source_url="https://careers.acme.example/about",
                summarize=summarize_and_share_alias,
                client=self._client(page),
            )
        self.assertEqual(self._revision_rows(), baseline)

    def test_restore_replay_rejects_a_different_profile_version(self):
        first = refresh.refresh_company_context(
            self.store, self.source["id"], profile_id="fixture",
            expected_profile_version=self.profile_version, expected_revision=0,
            request_id="restore-replay-version-one",
            source_url="https://careers.acme.example/about",
            summarize=self._summarize(), client=self._client(),
        )
        restored = refresh.restore_generated_company_context(
            self.store, first["id"], profile_id="fixture",
            company_source_id=self.source["id"],
            expected_profile_version=self.profile_version,
            request_id="restore-replay-version",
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
                request_id="restore-replay-version",
            )
        self.assertEqual(self._revision_rows(), baseline)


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
