"""Connected profile-scoped generated company-context routes over SQLite."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskRouter
from services.audit_history import record_company_source_enrolled
from services.company_discovery.company_context_refresh import (
    approved_generated_company_context,
    refresh_company_context,
    review_generated_company_context,
)
from services.company_discovery.domains import confirm_company_name, record_company_domain
from services.company_discovery.public_client import (
    PublicCompanyClient,
    PublicFetchError,
)
from services.company_discovery.sources import upsert_company_job_source
from services.documents.cover_letter_preview import (
    cover_letter_preview_fingerprint_for_store,
)


PROFILE = {
    "id": "fixture", "name": "Alex Fixture", "email": "alex@example.test",
    "facts": [
        {"id": "python", "text": "Python", "kind": "skill",
         "source": "fictional-test-profile", "verified": True,
         "user_approved": True, "confidence": 100},
        {"id": "unapproved", "text": "Unapproved synthetic claim",
         "kind": "skill", "source": "fictional-test-profile",
         "verified": True, "user_approved": False, "confidence": 100},
        {"id": "pending", "text": "Pending synthetic claim", "kind": "skill",
         "source": "fictional-test-profile", "verified": False,
         "user_approved": False, "confidence": 100},
    ],
}
OTHER_PROFILE = {
    **PROFILE, "id": "other", "name": "Other Fixture",
    "email": "other@example.test",
}


def _jsonld_page(description, *, name="Acme",
                 url="https://careers.acme.example/about"):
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
        "</head><body>Acme page</body></html>"
    )


class SyntheticClient:
    def __init__(self, pages=None, error=None):
        self.pages = pages or {"/about": "Acme builds regional infrastructure."}
        self.error = error
        self.requested = []

    def get(self, url):
        self.requested.append(url)
        if self.error is not None:
            raise self.error
        request = httpx.Request("GET", url)
        body = self.pages.get(request.url.path, self.pages.get("default"))
        if body is None:
            raise AssertionError(f"unexpected synthetic path: {request.url.path}")
        return httpx.Response(
            200, text=body,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )


class SyntheticProvider:
    name = "synthetic"

    def __init__(self, raw=None, *, capabilities=None, error=None):
        self.raw = raw
        self.capabilities = (
            capabilities
            if capabilities is not None
            else ProviderCapabilities(text_generation=True, structured_output=True)
        )
        self.error = error
        self.calls = []

    def generate(self, **request):
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return self.raw


class CompanyContextRefreshMountTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-context-refresh-mount-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'mount.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(lambda: self.store.engine.dispose())
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile_version = self.store.save_profile(PROFILE)
        self.other_version = self.store.save_profile(OTHER_PROFILE)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "acme", "name": "Acme", "domain": "acme.example",
            })
            upsert(connection, m.companies, {
                "id": "beta", "name": "Beta", "domain": "beta.example",
            })
        record_company_domain(
            self.store, "acme", "acme.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic verified record"],
        )
        record_company_domain(
            self.store, "beta", "beta.example",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic beta verified record"],
        )
        self.source = upsert_company_job_source(
            self.store, company_id="acme", provider="rss",
            tenant_identifier="acme",
            career_url="https://careers.acme.example/jobs",
            feed_url="https://careers.acme.example/jobs.xml",
            collection_strategy="RSS", confidence=0.90,
            profile_id="fixture",
        )
        self.beta_source = upsert_company_job_source(
            self.store, company_id="beta", provider="rss",
            tenant_identifier="beta",
            career_url="https://careers.beta.example/jobs",
            feed_url="https://careers.beta.example/jobs.xml",
            collection_strategy="RSS", confidence=0.90,
            profile_id="other",
        )
        self.clients = []
        self.pages = {"/about": "Acme builds regional infrastructure."}
        self.fetch_error = None
        self.router_factory_calls = 0

    def _open_app(self, *, store=None, client_factory=None, router_factory=None):
        store = store or self.store
        app = create_app(
            store, "http://127.0.0.1:8090", self.root,
            operation_mode="PERSONAL",
            company_context_client_factory=client_factory,
            company_context_router_factory=router_factory,
        )
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def _client_factory(self, _url):
        client = SyntheticClient(pages=self.pages, error=self.fetch_error)
        self.clients.append(client)
        return client

    def _router_factory(self, provider):
        def factory(configuration):
            self.router_factory_calls += 1
            return AITaskRouter(
                configuration,
                provider_factory=lambda _name: provider,
            )
        return factory

    @staticmethod
    def _valid_summary(summary="Acme builds regional infrastructure."):
        return json.dumps({
            "company_name": "Acme",
            "industry": "Regional infrastructure",
            "summary": summary,
            "key_signals": ["Regional infrastructure"],
        })

    def _enable_provider(self, profile_id="fixture"):
        self.store.save_ai_task_settings(profile_id, {
            "company_summarization": {
                "provider": "openai", "model": "synthetic-model",
            },
        })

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

    def _seed_revision(self, *, profile_id="fixture", profile_version=None,
                       source_id=None, source_url="https://careers.acme.example/about",
                       request_id="seed-revision", approved=True,
                       summary="Acme builds regional infrastructure."):
        source_id = source_id or self.source["id"]
        profile_version = profile_version or self.profile_version
        client = SyntheticClient(pages={"/about": summary})

        def summarize(_payload):
            return self._valid_summary(summary)

        revision = refresh_company_context(
            self.store, source_id, profile_id=profile_id,
            expected_profile_version=profile_version, expected_revision=0,
            request_id=request_id, source_url=source_url,
            summarize=summarize, client=client,
        )
        if approved:
            revision = review_generated_company_context(
                self.store, revision["id"], profile_id=profile_id,
                company_source_id=source_id, approved=True,
                content_sha256=revision["content_sha256"],
            )
        return revision

    def _list_request(self, client, profile_id, source_id, *,
                      profile_version, header=None):
        headers = (
            {"X-Profile-ID": header}
            if header is not None else {"X-Profile-ID": profile_id}
        )
        return client.get(
            f"/profiles/{profile_id}/company-sources/{source_id}/generated-contexts",
            params={"profile_version": profile_version}, headers=headers,
        )

    def _refresh_request(self, client, profile_id, source_id, *,
                         profile_version, expected_revision, request_id,
                         source_url="https://careers.acme.example/about",
                         header=None):
        headers = (
            {"X-Profile-ID": header}
            if header is not None else {"X-Profile-ID": profile_id}
        )
        return client.post(
            f"/profiles/{profile_id}/company-sources/{source_id}/"
            "generated-contexts/refresh",
            headers=headers,
            json={
                "expected_profile_version": profile_version,
                "expected_revision": expected_revision,
                "request_id": request_id,
                "source_url": source_url,
            },
        )

    def _review_request(self, client, profile_id, source_id, revision_id, *,
                        profile_version, approved, content_sha256,
                        header=None):
        headers = (
            {"X-Profile-ID": header}
            if header is not None else {"X-Profile-ID": profile_id}
        )
        return client.post(
            f"/profiles/{profile_id}/company-sources/{source_id}/"
            f"generated-contexts/{revision_id}/review",
            headers=headers,
            json={
                "profile_version": profile_version,
                "approved": approved,
                "content_sha256": content_sha256,
            },
        )

    def _restore_request(self, client, profile_id, source_id, revision_id, *,
                         profile_version, request_id, header=None):
        headers = (
            {"X-Profile-ID": header}
            if header is not None else {"X-Profile-ID": profile_id}
        )
        return client.post(
            f"/profiles/{profile_id}/company-sources/{source_id}/"
            f"generated-contexts/{revision_id}/restore",
            headers=headers,
            json={
                "expected_profile_version": profile_version,
                "request_id": request_id,
            },
        )

    def test_default_and_capability_disabled_providers_do_not_fetch_or_mutate(self):
        accepted = self._seed_revision(request_id="seed-accepted-provider")
        client = self._open_app(client_factory=self._client_factory)
        baseline = self._rows()

        defaults = client.get("/profiles/fixture/ai-task-settings")
        self.assertEqual(defaults.status_code, 200, defaults.text)
        tasks = defaults.json()["tasks"]
        self.assertEqual(
            tasks["company_summarization"],
            {"provider": "disabled", "model": None},
        )
        self.assertTrue(all(
            row == {"provider": "disabled", "model": None}
            for row in tasks.values()
        ))

        with patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("disabled provider must not fetch"),
        ):
            response = self._refresh_request(
                client, "fixture", self.source["id"],
                profile_version=self.profile_version, expected_revision=1,
                request_id="mount-default-disabled",
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "AI_PROVIDER_DISABLED")
        self.assertEqual(self.clients, [])
        self.assertEqual(self.router_factory_calls, 0)
        self.assertEqual(self._rows(), baseline)
        self.assertEqual(
            [row["id"] for row in self._revision_rows()], [accepted["id"]],
        )

        self._enable_provider()
        provider = SyntheticProvider(
            self._valid_summary(),
            capabilities=ProviderCapabilities(
                text_generation=True, structured_output=False,
            ),
        )
        capability_client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        baseline = self._rows()
        with patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("capability-disabled provider must not fetch"),
        ):
            response = self._refresh_request(
                capability_client, "fixture", self.source["id"],
                profile_version=self.profile_version, expected_revision=1,
                request_id="mount-capability-disabled",
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()["detail"]["code"], "AI_STRUCTURED_OUTPUT_UNSUPPORTED",
        )
        self.assertEqual(self.clients, [])
        self.assertEqual(provider.calls, [])
        self.assertEqual(self._rows(), baseline)
        self.assertEqual(
            [row["id"] for row in self._revision_rows()], [accepted["id"]],
        )

    def test_shared_ats_origin_and_capability_disabled_source_leave_rows_untouched(self):
        accepted = self._seed_revision(request_id="seed-accepted-source")
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "legacyats", "name": "Legacy ATS Employer",
                "domain": "boards.greenhouse.io",
            })
        record_company_domain(
            self.store, "legacyats", "boards.greenhouse.io",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic legacy shared origin"],
        )
        legacy_source = upsert_company_job_source(
            self.store, company_id="legacyats", provider="greenhouse",
            tenant_identifier="legacyats",
            career_url="https://boards.greenhouse.io/acme",
            feed_url="https://boards.greenhouse.io/acme/jobs.xml",
            collection_strategy="API", confidence=0.90,
            profile_id="fixture",
        )
        self._enable_provider()
        provider = SyntheticProvider(self._valid_summary())
        client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        baseline = self._rows()

        shared_response = self._refresh_request(
            client, "fixture", legacy_source["id"],
            profile_version=self.profile_version, expected_revision=0,
            request_id="mount-shared-ats",
            source_url="https://boards.greenhouse.io/acme",
        )
        self.assertEqual(shared_response.status_code, 409, shared_response.text)
        self.assertEqual(
            shared_response.json()["detail"]["code"],
            "COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY",
        )
        shared_url_response = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-shared-ats-url",
            source_url="https://boards.greenhouse.io/acme",
        )
        self.assertEqual(shared_url_response.status_code, 409, shared_url_response.text)
        self.assertEqual(
            shared_url_response.json()["detail"]["code"],
            "COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY",
        )
        self.assertEqual(self.clients, [])
        self.assertEqual(provider.calls, [])
        self.assertEqual(self._rows(), baseline)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == self.source["id"],
            ).values(collection_strategy="UNKNOWN"))
        disabled_baseline = self._rows()
        capability_response = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-source-capability-disabled",
        )
        self.assertEqual(capability_response.status_code, 409, capability_response.text)
        self.assertEqual(
            capability_response.json()["detail"]["code"],
            "COMPANY_CONTEXT_SOURCE_CAPABILITY_DISABLED",
        )
        self.assertEqual(self.clients, [])
        self.assertEqual(provider.calls, [])
        self.assertEqual(self._rows(), disabled_baseline)
        history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(
            [row["id"] for row in history.json()["revisions"]],
            [accepted["id"]],
        )

    def test_wrong_profile_source_and_version_are_refused_before_revision_access(self):
        accepted = self._seed_revision(request_id="seed-accepted-scope")
        with self.store.engine.begin() as connection:
            record_company_source_enrolled(
                connection, "other", "acme", self.source["id"],
            )
        other_revision = self._seed_revision(
            profile_id="other", profile_version=self.other_version,
            request_id="seed-other-revision",
        )
        self._enable_provider()
        provider = SyntheticProvider(self._valid_summary())
        client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        baseline = self._rows()

        wrong_header = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-wrong-header", header="other",
        )
        self.assertEqual(wrong_header.status_code, 404, wrong_header.text)
        self.assertEqual(
            wrong_header.json()["detail"]["code"],
            "COMPANY_CONTEXT_PROFILE_NOT_FOUND",
        )
        wrong_source = self._refresh_request(
            client, "fixture", self.beta_source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-wrong-source",
            source_url="https://careers.beta.example/about",
        )
        self.assertEqual(wrong_source.status_code, 404, wrong_source.text)
        self.assertEqual(
            wrong_source.json()["detail"]["code"],
            "COMPANY_CONTEXT_SOURCE_NOT_FOUND",
        )
        stale_version = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version="0" * 64, expected_revision=1,
            request_id="mount-stale-version",
        )
        self.assertEqual(stale_version.status_code, 409, stale_version.text)
        self.assertEqual(
            stale_version.json()["detail"]["code"],
            "COMPANY_CONTEXT_PROFILE_VERSION_STALE",
        )
        wrong_header_list = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, header="other",
        )
        self.assertEqual(wrong_header_list.status_code, 404)
        wrong_source_list = self._list_request(
            client, "fixture", self.beta_source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(wrong_source_list.status_code, 404)
        stale_list = self._list_request(
            client, "fixture", self.source["id"],
            profile_version="0" * 64,
        )
        self.assertEqual(stale_list.status_code, 409)
        wrong_header_review = self._review_request(
            client, "fixture", self.source["id"], accepted["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=accepted["content_sha256"], header="other",
        )
        self.assertEqual(wrong_header_review.status_code, 404)
        wrong_source_review = self._review_request(
            client, "fixture", self.beta_source["id"], accepted["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=accepted["content_sha256"],
        )
        self.assertEqual(wrong_source_review.status_code, 404)
        cross_profile_review = self._review_request(
            client, "fixture", self.source["id"], other_revision["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=other_revision["content_sha256"],
        )
        self.assertEqual(cross_profile_review.status_code, 404, cross_profile_review.text)
        self.assertEqual(
            cross_profile_review.json()["detail"]["code"],
            "COMPANY_CONTEXT_REVISION_NOT_FOUND",
        )
        stale_review = self._review_request(
            client, "fixture", self.source["id"], accepted["id"],
            profile_version="0" * 64, approved=True,
            content_sha256=accepted["content_sha256"],
        )
        self.assertEqual(stale_review.status_code, 409)
        self.assertEqual(self.clients, [])
        self.assertEqual(provider.calls, [])
        self.assertEqual(self._rows(), baseline)

        owned_history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(owned_history.status_code, 200, owned_history.text)
        self.assertEqual(
            [row["id"] for row in owned_history.json()["revisions"]],
            [accepted["id"]],
        )
        other_history = self._list_request(
            client, "other", self.source["id"],
            profile_version=self.other_version,
        )
        self.assertEqual(other_history.status_code, 200, other_history.text)
        self.assertEqual(
            [row["id"] for row in other_history.json()["revisions"]],
            [other_revision["id"]],
        )

    def test_connected_refresh_review_typed_output_failed_refresh_and_reopen(self):
        self._enable_provider()
        provider = SyntheticProvider(raw='{"company_name": "Acme"}')
        client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        empty_baseline = self._rows()
        invalid = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=0,
            request_id="mount-invalid-typed-output",
        )
        self.assertEqual(invalid.status_code, 409, invalid.text)
        self.assertEqual(
            invalid.json()["detail"]["code"], "COMPANY_CONTEXT_SUMMARY_INVALID",
        )
        self.assertEqual(len(provider.calls), 1)
        call = provider.calls[0]
        self.assertEqual(call["task"], "company_summarization")
        self.assertEqual(call["model"], "synthetic-model")
        self.assertIn("key_signals", call["response_schema"]["properties"])
        self.assertIn("Python", call["prompt"])
        self.assertIn("Acme builds regional infrastructure.", call["prompt"])
        self.assertNotIn("Unapproved synthetic claim", call["prompt"])
        self.assertNotIn("Pending synthetic claim", call["prompt"])
        self.assertNotIn("alex@example.test", call["prompt"])
        self.assertEqual(self._rows(), empty_baseline)
        self.assertEqual(len(self.clients), 1)
        self.assertEqual(
            self.clients[0].requested,
            ["https://careers.acme.example/about"],
        )

        provider.raw = self._valid_summary()
        first = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=0,
            request_id="mount-refresh-one",
        )
        self.assertEqual(first.status_code, 201, first.text)
        revision = first.json()
        self.assertEqual(revision["revision"], 1)
        self.assertEqual(revision["content_origin"], "GENERATED")
        self.assertEqual(revision["content_status"], "SOURCE_GROUNDED")
        self.assertEqual(revision["review_state"], "PENDING")
        self.assertFalse(revision["user_reviewed"])
        self.assertFalse(revision["user_approved"])
        self.assertIsNone(revision["reviewed_at"])
        self.assertEqual(revision["profile_version"], self.profile_version)
        self.assertEqual(revision["approved_fact_ids"], ["python"])
        self.assertEqual(revision["identity_status"], "VERIFIED")
        self.assertEqual(
            revision["source_snapshot"]["text_excerpt"],
            "Acme builds regional infrastructure.",
        )
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(len(self.clients), 2)

        wrong_hash = self._review_request(
            client, "fixture", self.source["id"], revision["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256="0" * 64,
        )
        self.assertEqual(wrong_hash.status_code, 409, wrong_hash.text)
        self.assertEqual(
            wrong_hash.json()["detail"]["code"],
            "COMPANY_CONTEXT_CONTENT_CHANGED",
        )
        pending_row = self._revision_rows()[0]
        self.assertEqual(pending_row["review_state"], "PENDING")

        reviewed = self._review_request(
            client, "fixture", self.source["id"], revision["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        accepted = reviewed.json()
        self.assertEqual(accepted["review_state"], "APPROVED")
        self.assertTrue(accepted["user_reviewed"])
        self.assertTrue(accepted["user_approved"])
        accepted_row = self._revision_rows()[0]
        accepted_baseline = self._rows()

        self.fetch_error = PublicFetchError("HTTP_STATUS_ERROR")
        provider_calls_before = len(provider.calls)
        failed = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-failed-refresh",
        )
        self.assertEqual(failed.status_code, 409, failed.text)
        self.assertEqual(
            failed.json()["detail"]["code"], "COMPANY_CONTEXT_FETCH_FAILED",
        )
        self.assertEqual(len(provider.calls), provider_calls_before)
        self.assertEqual(self._rows(), accepted_baseline)

        self.fetch_error = None
        provider.raw = json.dumps({
            "company_name": "Acme", "industry": "Regional infrastructure",
            "summary": "Acme builds regional infrastructure.",
            "key_signals": "not-a-list",
        })
        invalid_after = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-invalid-after-accepted",
        )
        self.assertEqual(invalid_after.status_code, 409, invalid_after.text)
        self.assertEqual(
            invalid_after.json()["detail"]["code"],
            "COMPANY_CONTEXT_SUMMARY_INVALID",
        )
        self.assertEqual(self._rows(), accepted_baseline)
        self.assertEqual(self._revision_rows()[0], accepted_row)

        # A fragment of a longer source word is not a quote of the source.
        provider.raw = self._valid_summary("Acme builds regional infra")
        unsupported = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-unsupported-fragment",
        )
        self.assertEqual(unsupported.status_code, 409, unsupported.text)
        self.assertEqual(
            unsupported.json()["detail"]["code"],
            "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED",
        )
        self.assertEqual(self._rows(), accepted_baseline)

        provider.raw = self._valid_summary("Acme expands regional infrastructure.")
        self.pages = {"/about": "Acme expands regional infrastructure."}
        second = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-refresh-two",
        )
        self.assertEqual(second.status_code, 201, second.text)
        second_revision = second.json()
        self.assertEqual(second_revision["revision"], 2)
        self.assertEqual(second_revision["review_state"], "PENDING")
        self.assertFalse(second_revision["user_approved"])
        history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(history.status_code, 200, history.text)
        rows = history.json()["revisions"]
        self.assertEqual([row["revision"] for row in rows], [2, 1])
        self.assertEqual(
            [row["review_state"] for row in rows], ["PENDING", "APPROVED"],
        )
        self.assertEqual(rows[1]["content_sha256"], revision["content_sha256"])
        self.assertEqual(rows[1]["source_snapshot_sha256"],
                         revision["source_snapshot_sha256"])
        self.assertEqual(self._revision_rows()[0], accepted_row)

        second_review = self._review_request(
            client, "fixture", self.source["id"], second_revision["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=second_revision["content_sha256"],
        )
        self.assertEqual(second_review.status_code, 200, second_review.text)
        self.assertTrue(second_review.json()["user_approved"])

        client.close()
        self.store.engine.dispose()
        reopened = Store(self.url)
        self.addCleanup(lambda: reopened.engine.dispose())
        reopened_client = self._open_app(store=reopened)
        reopened_history = reopened_client.get(
            f"/profiles/fixture/company-sources/{self.source['id']}/"
            "generated-contexts",
            params={"profile_version": self.profile_version},
        )
        self.assertEqual(reopened_history.status_code, 200, reopened_history.text)
        reopened_rows = reopened_history.json()["revisions"]
        self.assertEqual([row["revision"] for row in reopened_rows], [2, 1])
        self.assertEqual(
            [row["id"] for row in reopened_rows],
            [second_revision["id"], revision["id"]],
        )
        self.assertEqual(
            reopened_rows[1]["content_sha256"], revision["content_sha256"],
        )
        self.assertEqual(
            reopened_rows[1]["source_snapshot_sha256"],
            revision["source_snapshot_sha256"],
        )
        self.assertTrue(reopened_rows[1]["user_approved"])
        self.assertEqual(self._revision_rows(reopened)[0], accepted_row)

    def test_statement_provenance_round_trip_and_failed_refresh_preserve_approval(self):
        self._enable_provider()
        provider = SyntheticProvider(self._valid_summary())
        client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        page = _jsonld_page("Acme builds regional infrastructure.")
        self.pages = {"/about": page}

        created = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=0,
            request_id="mount-statement-one",
        )
        self.assertEqual(created.status_code, 201, created.text)
        revision = created.json()
        statement = revision["source_snapshot"]["employer_statement"]
        self.assertEqual(
            set(statement),
            {
                "statement_kind", "statement", "organization_name",
                "attribution", "canonical_url", "response_sha256",
                "statement_sha256",
            },
        )
        self.assertEqual(statement["statement"], "Acme builds regional infrastructure.")
        self.assertEqual(statement["organization_name"], "Acme")
        self.assertEqual(
            statement["statement_kind"], "ORGANIZATION_DESCRIPTION",
        )
        self.assertEqual(
            statement["attribution"], "EMPLOYER_STRUCTURED_PAGE_STATEMENT",
        )
        self.assertEqual(
            statement["canonical_url"], "https://careers.acme.example/about",
        )
        self.assertEqual(
            statement["response_sha256"],
            hashlib.sha256(page.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(revision["source_snapshot_integrity"], "VALID")
        self.assertEqual(revision["review_state"], "PENDING")
        self.assertFalse(revision["user_approved"])
        self.assertEqual(len(provider.calls), 1)
        prompt = provider.calls[0]["prompt"]
        self.assertIn("Acme builds regional infrastructure.", prompt)
        self.assertIn("employer_statement", prompt)
        self.assertNotIn("Unapproved synthetic claim", prompt)
        self.assertNotIn("Pending synthetic claim", prompt)
        self.assertNotIn("alex@example.test", prompt)

        reviewed = self._review_request(
            client, "fixture", self.source["id"], revision["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        accepted = reviewed.json()
        self.assertTrue(accepted["user_approved"])
        self.assertEqual(accepted["source_snapshot"]["employer_statement"], statement)
        accepted_baseline = self._rows()

        self.pages = {
            "/about": '<html><script type="application/ld+json">{broken</script></html>',
        }
        failed = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-statement-invalid",
        )
        self.assertEqual(failed.status_code, 409, failed.text)
        self.assertEqual(
            failed.json()["detail"]["code"], "COMPANY_CONTEXT_STATEMENT_INVALID",
        )
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(self._rows(), accepted_baseline)

        history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(history.status_code, 200, history.text)
        rows = history.json()["revisions"]
        self.assertEqual([row["revision"] for row in rows], [1])
        self.assertEqual(
            rows[0]["source_snapshot"]["employer_statement"], statement,
        )
        self.assertTrue(rows[0]["user_approved"])
        self.assertEqual(rows[0]["source_snapshot_integrity"], "VALID")

        tampered = json.loads(json.dumps(accepted["source_snapshot"]))
        tampered["employer_statement"]["statement"] = "Forged company claim."
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == revision["id"],
            ).values(source_snapshot=tampered))
        tampered_history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(tampered_history.status_code, 200, tampered_history.text)
        tampered_row = tampered_history.json()["revisions"][0]
        self.assertEqual(tampered_row["source_snapshot_integrity"], "MISMATCH")
        self.assertFalse(tampered_row["user_approved"])
        tampered_review = self._review_request(
            client, "fixture", self.source["id"], revision["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=revision["content_sha256"],
        )
        self.assertEqual(tampered_review.status_code, 409, tampered_review.text)
        self.assertEqual(
            tampered_review.json()["detail"]["code"],
            "COMPANY_CONTEXT_CONTENT_CHANGED",
        )

    def test_restore_route_appends_pending_revision_without_fetch_or_provider(self):
        first = self._seed_revision(
            request_id="mount-restore-source-one",
            summary="Acme builds regional infrastructure.",
        )
        self._enable_provider()
        self.pages = {"/about": "Acme expands regional infrastructure."}
        provider = SyntheticProvider(
            self._valid_summary("Acme expands regional infrastructure."),
        )
        client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        created = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-restore-source-two",
        )
        self.assertEqual(created.status_code, 201, created.text)
        second = created.json()
        reviewed_second = self._review_request(
            client, "fixture", self.source["id"], second["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=second["content_sha256"],
        )
        self.assertEqual(reviewed_second.status_code, 200, reviewed_second.text)
        client_count = len(self.clients)
        provider_call_count = len(provider.calls)
        baseline_revision_ids = [
            row["id"] for row in self._revision_rows()
        ]
        with patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("restore route must not fetch"),
        ):
            restored = self._restore_request(
                client, "fixture", self.source["id"], first["id"],
                profile_version=self.profile_version,
                request_id="mount-restore-to-one",
            )
        self.assertEqual(restored.status_code, 201, restored.text)
        revised = restored.json()
        self.assertEqual(revised["revision"], 3)
        self.assertEqual(revised["review_state"], "PENDING")
        self.assertFalse(revised["user_reviewed"])
        self.assertFalse(revised["user_approved"])
        self.assertIsNone(revised["reviewed_at"])
        self.assertEqual(revised["content"], first["content"])
        self.assertEqual(revised["content_sha256"], first["content_sha256"])
        self.assertEqual(revised["source_snapshot"], first["source_snapshot"])
        self.assertEqual(
            revised["source_snapshot_sha256"], first["source_snapshot_sha256"],
        )
        self.assertEqual(revised["approved_fact_ids"], ["python"])
        self.assertTrue(revised["profile_current"])
        self.assertEqual(len(self.clients), client_count)
        self.assertEqual(len(provider.calls), provider_call_count)
        self.assertEqual(
            [row["id"] for row in self._revision_rows()],
            baseline_revision_ids + [revised["id"]],
        )
        replay = self._restore_request(
            client, "fixture", self.source["id"], first["id"],
            profile_version=self.profile_version,
            request_id="mount-restore-to-one",
        )
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["id"], revised["id"])
        self.assertEqual(
            [row["id"] for row in self._revision_rows()],
            baseline_revision_ids + [revised["id"]],
        )

        conflict = self._restore_request(
            client, "fixture", self.source["id"], second["id"],
            profile_version=self.profile_version,
            request_id="mount-restore-to-one",
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(
            conflict.json()["detail"]["code"],
            "COMPANY_CONTEXT_REQUEST_CONFLICT",
        )
        wrong_header = self._restore_request(
            client, "fixture", self.source["id"], first["id"],
            profile_version=self.profile_version,
            request_id="mount-restore-wrong-header", header="other",
        )
        self.assertEqual(wrong_header.status_code, 404, wrong_header.text)
        self.assertEqual(
            wrong_header.json()["detail"]["code"],
            "COMPANY_CONTEXT_PROFILE_NOT_FOUND",
        )
        wrong_source = self._restore_request(
            client, "fixture", self.beta_source["id"], first["id"],
            profile_version=self.profile_version,
            request_id="mount-restore-wrong-source",
        )
        self.assertEqual(wrong_source.status_code, 404, wrong_source.text)
        stale_version = self._restore_request(
            client, "fixture", self.source["id"], first["id"],
            profile_version="0" * 64,
            request_id="mount-restore-stale-version",
        )
        self.assertEqual(stale_version.status_code, 409, stale_version.text)
        self.assertEqual(
            stale_version.json()["detail"]["code"],
            "COMPANY_CONTEXT_PROFILE_VERSION_STALE",
        )
        missing_target = self._restore_request(
            client, "fixture", self.source["id"], "missing-revision",
            profile_version=self.profile_version,
            request_id="mount-restore-missing-target",
        )
        self.assertEqual(missing_target.status_code, 404, missing_target.text)
        self.assertEqual(
            missing_target.json()["detail"]["code"],
            "COMPANY_CONTEXT_REVISION_NOT_FOUND",
        )
        invalid_body = client.post(
            f"/profiles/fixture/company-sources/{self.source['id']}/"
            f"generated-contexts/{first['id']}/restore",
            headers={"X-Profile-ID": "fixture"},
            json={
                "expected_profile_version": self.profile_version,
                "request_id": "invalid request id",
            },
        )
        self.assertEqual(invalid_body.status_code, 422, invalid_body.text)
        self.assertEqual(
            invalid_body.json()["detail"]["code"],
            "COMPANY_CONTEXT_REQUEST_ID_INVALID",
        )
        self.assertEqual(len(self.clients), client_count)
        self.assertEqual(len(provider.calls), provider_call_count)
        self.assertEqual(
            [row["id"] for row in self._revision_rows()],
            baseline_revision_ids + [revised["id"]],
        )

        reviewed = self._review_request(
            client, "fixture", self.source["id"], revised["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=revised["content_sha256"],
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["review_state"], "APPROVED")
        history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(history.status_code, 200, history.text)
        rows = history.json()["revisions"]
        self.assertEqual([row["revision"] for row in rows], [3, 2, 1])
        self.assertEqual(
            [row["review_state"] for row in rows],
            ["APPROVED", "APPROVED", "APPROVED"],
        )
        self.assertEqual(rows[2]["content_sha256"], first["content_sha256"])
        self.assertEqual(rows[0]["content_sha256"], first["content_sha256"])

    def test_restored_archived_evidence_revision_survives_store_reopen_via_normal_endpoint(self):
        self._enable_provider()
        provider = SyntheticProvider(self._valid_summary())
        client = self._open_app(
            client_factory=self._client_factory,
            router_factory=self._router_factory(provider),
        )
        page_one = _jsonld_page("Acme builds regional infrastructure.")
        self.pages = {"/about": page_one}
        expected_statement = {
            "statement_kind": "ORGANIZATION_DESCRIPTION",
            "statement": "Acme builds regional infrastructure.",
            "organization_name": "Acme",
            "attribution": "EMPLOYER_STRUCTURED_PAGE_STATEMENT",
            "canonical_url": "https://careers.acme.example/about",
            "response_sha256": hashlib.sha256(page_one.encode("utf-8")).hexdigest(),
            "statement_sha256": hashlib.sha256(
                b"Acme builds regional infrastructure.").hexdigest(),
        }
        job_id = "job-archived-context-readback"
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id, "company_id": "acme", "requisition": job_id,
                "title": "Systems Administrator",
                "description": "Responsibilities:\nMaintain Python systems.",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {"required_skills": ["Python"]},
            })
            upsert(connection, m.postings, {
                "id": job_id + "-posting", "job_id": job_id,
                "source": "company-feed:" + self.source["id"],
                "source_job_id": job_id,
                "source_url": "https://careers.acme.example/jobs.xml",
                "application_url": "https://careers.acme.example/jobs/1",
                "raw": {"id": job_id}, "fetched_at": "2026-12-20T00:00:00Z",
            })
        confirm_company_name(
            self.store, "acme", "Acme", profile_id="fixture", job_id=job_id,
        )

        first_response = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=0,
            request_id="mount-archived-one",
        )
        self.assertEqual(first_response.status_code, 201, first_response.text)
        first = first_response.json()
        first_review = self._review_request(
            client, "fixture", self.source["id"], first["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=first["content_sha256"],
        )
        self.assertEqual(first_review.status_code, 200, first_review.text)

        self.pages = {"/about": "Acme expands regional infrastructure."}
        provider.raw = self._valid_summary("Acme expands regional infrastructure.")
        second_response = self._refresh_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version, expected_revision=1,
            request_id="mount-archived-two",
        )
        self.assertEqual(second_response.status_code, 201, second_response.text)
        second = second_response.json()
        second_review = self._review_request(
            client, "fixture", self.source["id"], second["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=second["content_sha256"],
        )
        self.assertEqual(second_review.status_code, 200, second_review.text)

        client_count = len(self.clients)
        provider_call_count = len(provider.calls)
        with patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("restore route must not fetch"),
        ):
            restored_response = self._restore_request(
                client, "fixture", self.source["id"], first["id"],
                profile_version=self.profile_version,
                request_id="mount-archived-restore",
            )
        self.assertEqual(restored_response.status_code, 201, restored_response.text)
        restored = restored_response.json()
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(restored["review_state"], "PENDING")
        self.assertEqual(len(self.clients), client_count)
        self.assertEqual(len(provider.calls), provider_call_count)

        # Reopen Store while the restored archived evidence revision is PENDING.
        client.close()
        self.store.engine.dispose()
        reopened_pending = Store(self.url)
        pending_client = self._open_app(store=reopened_pending)
        try:
            pending_history = self._list_request(
                pending_client, "fixture", self.source["id"],
                profile_version=self.profile_version,
            )
            self.assertEqual(pending_history.status_code, 200, pending_history.text)
            rows = pending_history.json()["revisions"]
            self.assertEqual([row["revision"] for row in rows], [3, 2, 1])
            self.assertEqual(
                [row["review_state"] for row in rows],
                ["PENDING", "APPROVED", "APPROVED"],
            )
            self.assertFalse(rows[0]["user_approved"])
            self.assertEqual(rows[0]["content_sha256"], first["content_sha256"])
            self.assertEqual(
                rows[0]["source_snapshot_sha256"], first["source_snapshot_sha256"],
            )
            self.assertEqual(
                rows[0]["source_snapshot"]["employer_statement"], expected_statement,
            )
            self.assertEqual(rows[0]["source_snapshot_integrity"], "VALID")
            selected = approved_generated_company_context(
                reopened_pending, self.source["id"], "fixture",
            )
            self.assertIsNotNone(selected)
            self.assertEqual(selected["id"], second["id"])

            approved_restored = self._review_request(
                pending_client, "fixture", self.source["id"], restored["id"],
                profile_version=self.profile_version, approved=True,
                content_sha256=restored["content_sha256"],
            )
            self.assertEqual(approved_restored.status_code, 200, approved_restored.text)
            self.assertTrue(approved_restored.json()["user_approved"])
        finally:
            pending_client.close()
            reopened_pending.engine.dispose()

        # Reopen Store again after approving the restored archived evidence revision.
        reopened_approved = Store(self.url)
        approved_client = self._open_app(store=reopened_approved)
        try:
            final_history = self._list_request(
                approved_client, "fixture", self.source["id"],
                profile_version=self.profile_version,
            )
            self.assertEqual(final_history.status_code, 200, final_history.text)
            final_rows = final_history.json()["revisions"]
            self.assertEqual([row["revision"] for row in final_rows], [3, 2, 1])
            self.assertEqual(
                [row["review_state"] for row in final_rows],
                ["APPROVED", "APPROVED", "APPROVED"],
            )
            self.assertEqual(final_rows[0]["id"], restored["id"])
            self.assertTrue(final_rows[0]["user_approved"])
            self.assertEqual(final_rows[0]["content_sha256"], first["content_sha256"])
            self.assertEqual(
                final_rows[0]["source_snapshot_sha256"],
                first["source_snapshot_sha256"],
            )
            self.assertEqual(
                final_rows[0]["source_snapshot"]["employer_statement"],
                expected_statement,
            )
            self.assertEqual(final_rows[0]["source_snapshot_integrity"], "VALID")
            self.assertEqual(final_rows[1]["id"], second["id"])
            self.assertEqual(final_rows[1]["content_sha256"], second["content_sha256"])
            self.assertEqual(
                final_rows[1]["source_snapshot_sha256"],
                second["source_snapshot_sha256"],
            )
            self.assertEqual(final_rows[2]["id"], first["id"])
            self.assertEqual(final_rows[2]["content_sha256"], first["content_sha256"])
            self.assertEqual(
                final_rows[2]["source_snapshot_sha256"],
                first["source_snapshot_sha256"],
            )

            with reopened_approved.engine.connect() as connection:
                job = dict(connection.execute(
                    select(m.jobs, m.companies.c.name.label("company")).select_from(
                        m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)
                    ).where(m.jobs.c.id == job_id)
                ).mappings().one())
            preview_response = approved_client.post(
                f"/profiles/fixture/jobs/{job_id}/cover-letter-preview",
                json={
                    "expected_profile_version": self.profile_version,
                    "expected_job_fingerprint": cover_letter_preview_fingerprint_for_store(
                        reopened_approved, job, "fixture",
                    ),
                },
            )
            self.assertEqual(preview_response.status_code, 200, preview_response.text)
            preview = preview_response.json()
            self.assertEqual(preview["company_context"]["id"], restored["id"])
            self.assertEqual(preview["company_context"]["revision"], 3)
            self.assertEqual(
                preview["company_context"]["content_sha256"], first["content_sha256"],
            )
            self.assertEqual(
                preview["company_context"]["source_snapshot_sha256"],
                first["source_snapshot_sha256"],
            )
            self.assertTrue(any(
                source["origin"] == "EMPLOYER_STATEMENT"
                and source["sentence"] == "Acme builds regional infrastructure."
                for claim in preview["company_claims"]
                for source in claim["sources"]
            ))
        finally:
            approved_client.close()
            reopened_approved.engine.dispose()

    def test_restore_route_refuses_renamed_company_or_unsupported_archived_revision(self):
        first = self._seed_revision(request_id="mount-restore-binding-seed")
        client = self._open_app(client_factory=self._client_factory)
        original_ids = [row["id"] for row in self._revision_rows()]
        client_count = len(self.clients)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == "acme",
            ).values(name="Globex Holdings"))
        renamed_history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(renamed_history.status_code, 200, renamed_history.text)
        renamed_rows = renamed_history.json()["revisions"]
        self.assertEqual(len(renamed_rows), 1)
        self.assertFalse(renamed_rows[0]["company_name_bound"])
        self.assertFalse(renamed_rows[0]["user_approved"])
        with patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("restore route must not fetch"),
        ):
            renamed_restore = self._restore_request(
                client, "fixture", self.source["id"], first["id"],
                profile_version=self.profile_version,
                request_id="mount-restore-renamed-target",
            )
        self.assertEqual(renamed_restore.status_code, 409, renamed_restore.text)
        self.assertEqual(
            renamed_restore.json()["detail"]["code"],
            "COMPANY_CONTEXT_SUMMARY_INVALID",
        )
        self.assertEqual([row["id"] for row in self._revision_rows()], original_ids)
        self.assertEqual(len(self.clients), client_count)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == "acme",
            ).values(name="Acme"))
        unsupported_content = json.dumps({
            "company_name": "Acme",
            "industry": "Regional infrastructure",
            "summary": "Acme operates across multiple regions.",
            "key_signals": ["Regional infrastructure"],
        }, sort_keys=True, separators=(",", ":"))
        unsupported_digest = hashlib.sha256(
            unsupported_content.encode("utf-8")).hexdigest()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_intelligence_revisions).where(
                m.company_intelligence_revisions.c.id == first["id"],
            ).values(
                content=unsupported_content,
                content_sha256=unsupported_digest,
            ))
        unsupported_history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(unsupported_history.status_code, 200, unsupported_history.text)
        unsupported_rows = unsupported_history.json()["revisions"]
        self.assertEqual(unsupported_rows[0]["source_support"], "UNSUPPORTED")
        self.assertFalse(unsupported_rows[0]["user_approved"])
        unsupported_restore = self._restore_request(
            client, "fixture", self.source["id"], first["id"],
            profile_version=self.profile_version,
            request_id="mount-restore-unsupported-target",
        )
        self.assertEqual(unsupported_restore.status_code, 409, unsupported_restore.text)
        self.assertEqual(
            unsupported_restore.json()["detail"]["code"],
            "COMPANY_CONTEXT_SUMMARY_UNSUPPORTED",
        )
        self.assertEqual([row["id"] for row in self._revision_rows()], original_ids)
        self.assertEqual(len(self.clients), client_count)

    def test_review_route_refuses_pending_revision_after_company_rename(self):
        pending = self._seed_revision(
            request_id="mount-review-binding-seed", approved=False,
        )
        client = self._open_app(client_factory=self._client_factory)
        original_rows = self._revision_rows()
        client_count = len(self.clients)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.companies).where(
                m.companies.c.id == "acme",
            ).values(name="Globex Holdings"))
        history = self._list_request(
            client, "fixture", self.source["id"],
            profile_version=self.profile_version,
        )
        self.assertEqual(history.status_code, 200, history.text)
        history_row = history.json()["revisions"][0]
        self.assertFalse(history_row["company_name_bound"])
        self.assertFalse(history_row["user_approved"])
        reviewed = self._review_request(
            client, "fixture", self.source["id"], pending["id"],
            profile_version=self.profile_version, approved=True,
            content_sha256=pending["content_sha256"],
        )
        self.assertEqual(reviewed.status_code, 409, reviewed.text)
        self.assertEqual(
            reviewed.json()["detail"]["code"],
            "COMPANY_CONTEXT_SUMMARY_INVALID",
        )
        self.assertEqual(self._revision_rows(), original_rows)
        self.assertEqual(len(self.clients), client_count)

        rejected = self._review_request(
            client, "fixture", self.source["id"], pending["id"],
            profile_version=self.profile_version, approved=False,
            content_sha256=pending["content_sha256"],
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["review_state"], "REJECTED")
        self.assertFalse(rejected.json()["user_approved"])
        self.assertFalse(rejected.json()["company_name_bound"])


if __name__ == "__main__":
    unittest.main()
