"""Company context in letters is optional, reviewed, and provenance-attributed."""
import copy
import hashlib
from pathlib import Path
import tempfile
import time
import unittest

import httpx
from sqlalchemy import select, update
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.company_context import (
    approved_company_context_for_job,
    review_company_context,
    save_company_context,
)
from services.company_discovery.domains import confirm_company_name, record_company_domain
from services.company_discovery.company_context_refresh import (
    approved_generated_company_context,
    refresh_company_context,
    review_generated_company_context,
)
from services.company_discovery.sources import upsert_company_job_source
from services.documents.cover_letter import build_cover_letter
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.integration.test_spine import PROFILE


def job_with_company_context(context=None):
    attributes = {"required_skills": ["Python"], "skill_evidence": "description_mentions"}
    if context is not None:
        attributes["approved_company_context"] = context
    return {
        "title": "Systems Administrator", "company": "Acme",
        "skills": ["Python"], "description": "Responsibilities:\nMaintain Linux systems.",
        "attributes": attributes,
    }


def approved_context():
    content = "Acme provides regional infrastructure support."
    return {
        "id": "context-1", "company_id": "acme", "company_source_id": "source-1",
        "version": 1, "content_origin": "USER_PROVIDED", "content_status": "UNVERIFIED",
        "content": content,
        "source_url": "https://careers.acme.example/about/company",
        "source_host": "careers.acme.example", "verified_domain": "acme.example",
        "source_identity_method": "VERIFIED_EXISTING_DOMAIN",
        "identity_status": "VERIFIED", "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "user_reviewed": True, "user_approved": True,
        "reviewed_at": "2026-10-08T00:00:00Z",
    }


class CompanyContextDocumentTests(unittest.TestCase):
    def test_renamed_company_never_reuses_context_approved_for_the_old_name(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(f"sqlite:///{(root / 'documents.db').as_posix()}")
            store.migrate()
            profile = dict(PROFILE)
            profile["facts"] = [
                *PROFILE["facts"],
                {
                    "id": "regional-python-accomplishment",
                    "text": "Restored critical Python services for three regional teams.",
                    "kind": "accomplishment",
                    "source": "fictional-test-profile",
                    "verified": True,
                    "user_approved": True,
                    "confidence": 98,
                },
            ]
            profile_version = store.save_profile(profile)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "acme", "name": "Acme", "domain": "acme.example",
                })
                upsert(connection, m.jobs, {
                    "id": "job-generated-context", "company_id": "acme",
                    "requisition": "REQ-GENERATED", "title": "Systems Administrator",
                    "description": "Responsibilities:\nMaintain Python systems.",
                    "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": {"required_skills": ["Python"]},
                })
                upsert(connection, m.routes, {
                    "id": "route-generated-context", "job_id": "job-generated-context",
                    "company_id": "acme", "provider": "rss", "tenant": "acme",
                    "requisition": "REQ-GENERATED",
                    "url": "https://careers.acme.example/jobs/1",
                })
            source = upsert_company_job_source(
                store, company_id="acme", provider="rss", tenant_identifier="acme",
                career_url="https://careers.acme.example/jobs",
                feed_url="https://careers.acme.example/jobs.xml",
                collection_strategy="RSS", confidence=0.90,
            )
            with store.engine.begin() as connection:
                upsert(connection, m.postings, {
                    "id": "generated-context-posting", "job_id": "job-generated-context",
                    "source": "company-feed:" + source["id"], "source_job_id": "REQ-GENERATED",
                    "source_url": "https://careers.acme.example/jobs.xml",
                    "application_url": "https://careers.acme.example/jobs/1",
                    "raw": {"id": "REQ-GENERATED"}, "fetched_at": "2026-12-20T00:00:00Z",
                })
            record_company_domain(
                store, "acme", "acme.example", "VERIFIED_EXISTING_DOMAIN",
                ["synthetic verified record"], confirmed_company_name="Acme",
            )
            confirm_company_name(
                store, "acme", "Acme", profile_id="fixture",
                job_id="job-generated-context",
            )
            # Model a company verified before VERIFIED_NAME records existed.
            # Re-recording its domain after a rename must not bless the new name.
            with store.engine.begin() as connection:
                connection.execute(m.company_aliases.delete().where(
                    m.company_aliases.c.company_id == "acme"))

            class SyntheticClient:
                def get(self, url):
                    request = httpx.Request("GET", url)
                    return httpx.Response(
                        200, content=b"Acme builds regional infrastructure.",
                        headers={"content-type": "text/plain"}, request=request,
                    )

            revision = refresh_company_context(
                store, source["id"], profile_id="fixture",
                expected_profile_version=profile_version, expected_revision=0,
                request_id="letter-generated-context",
                source_url="https://careers.acme.example/about",
                summarize=lambda _evidence: {
                    "company_name": "Acme", "industry": "Regional infrastructure",
                    "summary": "Acme builds regional infrastructure.",
                    "key_signals": ["Regional infrastructure"],
                },
                client=SyntheticClient(),
            )

            approved = review_generated_company_context(
                store, revision["id"], profile_id="fixture",
                company_source_id=source["id"], approved=True,
                content_sha256=revision["content_sha256"],
            )
            self.assertTrue(approved["user_approved"])
            self.assertIsNotNone(approved_generated_company_context(
                store, source["id"], "fixture"))

            # The verified domain stays the same, but the company is renamed. The
            # context was approved for "Acme" and must not describe "Globex".
            with store.engine.begin() as connection:
                connection.execute(update(m.companies).where(m.companies.c.id == "acme")
                                   .values(name="Globex Holdings"))
            record_company_domain(
                store, "acme", "acme.example", "VERIFIED_EXISTING_DOMAIN",
                ["repeated domain observation without name-bound evidence"],
                confirmed_company_name="Acme",
            )
            with store.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.company_aliases.c.id).where(
                    m.company_aliases.c.company_id == "acme",
                    m.company_aliases.c.alias_type == "VERIFIED_NAME",
                )).all(), [])
            self.assertIsNone(approved_generated_company_context(store, source["id"], "fixture"))

            # The renamed company is no longer a verified name: preparation still
            # produces the resume, but no letter is generated or approved for it.
            application_id = prepare(store, "job-generated-context", "fixture", root)
            documents = application_documents(store, application_id, root)
            with store.engine.connect() as connection:
                prepared_audit = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "DOCUMENTS_PREPARED",
                ).order_by(m.audit.c.timestamp.desc())).scalars().first()
            latest = max(row["version"] for row in documents)
            current_kinds = {row["kind"] for row in documents if row["version"] == latest}
            self.assertEqual(current_kinds, {"resume"})
            self.assertEqual(prepared_audit["omitted_documents"][0]["code"],
                             "COVER_LETTER_COMPANY_UNVERIFIED")
            self.assertTrue(prepared_audit["omitted_documents"][0]["reason"])
            self.assertFalse(any("Globex Holdings" in (row.get("preview_text") or "") for row in documents
                                 if row["kind"] == "cover-letter"))
            # Preview and approval use the same identity proof; it is now false.
            from services.company_discovery.company_context import company_identity_verified
            from services.documents.cover_letter import require_verified_company
            from services.documents.errors import PreparationError
            with store.engine.connect() as connection:
                self.assertFalse(company_identity_verified(
                    connection, "job-generated-context", "acme", "fixture"))
            with self.assertRaises(PreparationError) as blocked:
                require_verified_company(False)
            self.assertEqual(blocked.exception.code, "COVER_LETTER_COMPANY_UNVERIFIED")
            record_company_domain(
                store, "acme", "acme.example", "VERIFIED_EXISTING_DOMAIN",
                ["explicit exact-name confirmation"], confirmed_company_name="Globex Holdings",
            )
            with store.engine.connect() as connection:
                self.assertEqual(connection.execute(select(m.company_aliases.c.alias).where(
                    m.company_aliases.c.company_id == "acme",
                    m.company_aliases.c.alias_type == "VERIFIED_NAME",
                )).scalar_one(), "Globex Holdings")
            # A new refresh that still names the old company is refused before any write.
            with self.assertRaisesRegex(ValueError, "COMPANY_CONTEXT_SUMMARY_INVALID"):
                refresh_company_context(
                    store, source["id"], profile_id="fixture",
                    expected_profile_version=profile_version, expected_revision=1,
                    request_id="renamed-company-old-name",
                    source_url="https://careers.acme.example/about",
                    summarize=lambda _evidence: {
                        "company_name": "Acme", "industry": "Regional infrastructure",
                        "summary": "Acme builds regional infrastructure.",
                        "key_signals": ["Regional infrastructure"],
                    },
                    client=SyntheticClient(),
                )
            self.assertEqual(store.count("company_intelligence_revisions"), 1)
            store.engine.dispose()

    def test_reviewed_source_grounded_summary_is_used_in_cover_letter_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(f"sqlite:///{(root / 'documents.db').as_posix()}")
            store.migrate()
            profile = dict(PROFILE)
            profile["facts"] = [
                *PROFILE["facts"],
                {
                    "id": "regional-python-accomplishment",
                    "text": "Restored critical Python services for three regional teams.",
                    "kind": "accomplishment",
                    "source": "fictional-test-profile",
                    "verified": True,
                    "user_approved": True,
                    "confidence": 98,
                },
            ]
            profile_version = store.save_profile(profile)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "acme", "name": "Acme", "domain": "acme.example",
                })
                upsert(connection, m.jobs, {
                    "id": "job-generated-context", "company_id": "acme",
                    "requisition": "REQ-GENERATED", "title": "Systems Administrator",
                    "description": "Responsibilities:\nMaintain Python systems.",
                    "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": {"required_skills": ["Python"]},
                })
                upsert(connection, m.routes, {
                    "id": "route-generated-context", "job_id": "job-generated-context",
                    "company_id": "acme", "provider": "rss", "tenant": "acme",
                    "requisition": "REQ-GENERATED",
                    "url": "https://careers.acme.example/jobs/1",
                })
            source = upsert_company_job_source(
                store, company_id="acme", provider="rss", tenant_identifier="acme",
                career_url="https://careers.acme.example/jobs",
                feed_url="https://careers.acme.example/jobs.xml",
                collection_strategy="RSS", confidence=0.90,
            )
            with store.engine.begin() as connection:
                upsert(connection, m.postings, {
                    "id": "generated-context-posting", "job_id": "job-generated-context",
                    "source": "company-feed:" + source["id"], "source_job_id": "REQ-GENERATED",
                    "source_url": "https://careers.acme.example/jobs.xml",
                    "application_url": "https://careers.acme.example/jobs/1",
                    "raw": {"id": "REQ-GENERATED"}, "fetched_at": "2026-12-20T00:00:00Z",
                })
            record_company_domain(
                store, "acme", "acme.example", "VERIFIED_EXISTING_DOMAIN",
                ["synthetic verified record"], confirmed_company_name="Acme",
            )
            confirm_company_name(
                store, "acme", "Acme", profile_id="fixture",
                job_id="job-generated-context",
            )

            class SyntheticClient:
                def get(self, url):
                    request = httpx.Request("GET", url)
                    return httpx.Response(
                        200, content=b"Acme builds regional infrastructure.",
                        headers={"content-type": "text/plain"}, request=request,
                    )

            revision = refresh_company_context(
                store, source["id"], profile_id="fixture",
                expected_profile_version=profile_version, expected_revision=0,
                request_id="letter-generated-context",
                source_url="https://careers.acme.example/about",
                summarize=lambda _evidence: {
                    "company_name": "Acme", "industry": "Regional infrastructure",
                    "summary": "Acme builds regional infrastructure.",
                    "key_signals": ["Regional infrastructure"],
                },
                client=SyntheticClient(),
            )
            application_id = prepare(store, "job-generated-context", "fixture", root)
            pending_letter = next(
                row for row in application_documents(store, application_id, root)
                if row["kind"] == "cover-letter"
            )
            self.assertNotIn("Company context", pending_letter["preview_text"])

            approved = review_generated_company_context(
                store, revision["id"], profile_id="fixture",
                company_source_id=source["id"], approved=True,
                content_sha256=revision["content_sha256"],
            )
            self.assertTrue(approved["user_approved"])
            self.assertEqual(prepare(store, "job-generated-context", "fixture", root), application_id)
            store.engine.dispose()

            reopened = Store(f"sqlite:///{(root / 'documents.db').as_posix()}")
            try:
                documents = application_documents(reopened, application_id, root)
            finally:
                reopened.engine.dispose()
        letters = {row["version"]: row for row in documents if row["kind"] == "cover-letter"}
        self.assertEqual(set(letters), {1, 2})
        generated_letter = letters[2]
        self.assertIn("AI-GENERATED; SOURCE-GROUNDED; SOURCE IDENTITY VERIFIED; reviewed by you", generated_letter["preview_text"])
        self.assertIn("Acme builds regional infrastructure.", generated_letter["preview_text"])
        self.assertIn("https://careers.acme.example/about", generated_letter["preview_text"])
        self.assertIn("Application for Systems Administrator at Acme", generated_letter["preview_text"])
        self.assertIn("Maintain Python systems", generated_letter["preview_text"])
        self.assertIn("The posting explicitly requires: Python", generated_letter["preview_text"])
        self.assertIn("Restored critical Python services for three regional teams.",
                      generated_letter["preview_text"])
        self.assertIn("regional-python-accomplishment", generated_letter["fact_ids"])
        snapshot = generated_letter["generation_context"]["company_context"]
        self.assertEqual(snapshot["id"], revision["id"])
        self.assertEqual(snapshot["source_snapshot_sha256"], revision["source_snapshot_sha256"])
        self.assertEqual(generated_letter["generation_context"]["job_snapshot"]["company_context"], snapshot)
        self.assertIsNone(generated_letter["preview_error"])

    def test_letter_includes_only_reviewed_context_and_preserves_source_snapshot(self):
        paragraphs, context = build_cover_letter(
            PROFILE, job_with_company_context(approved_context()), PROFILE["facts"])

        attribution = next(value for value in paragraphs if "Company context" in value)
        self.assertIn("USER_PROVIDED", attribution)
        self.assertIn("CONTENT UNVERIFIED", attribution)
        self.assertIn("SOURCE IDENTITY VERIFIED", attribution)
        self.assertIn("https://careers.acme.example/about/company", attribution)
        self.assertIn("Acme provides regional infrastructure support.", attribution)
        self.assertEqual(context["company_context"]["id"], "context-1")
        self.assertEqual(context["company_context"]["content_sha256"], approved_context()["content_sha256"])
        self.assertEqual(context["job_snapshot"]["company_context"], approved_context())

    def test_letter_omits_absent_unverified_or_unapproved_context(self):
        unverified = approved_context() | {"identity_status": "UNVERIFIED"}
        unapproved = approved_context() | {"user_approved": False}
        for supplied in (None, unverified, unapproved):
            with self.subTest(supplied=supplied is not None):
                paragraphs, context = build_cover_letter(
                    PROFILE, job_with_company_context(supplied), PROFILE["facts"])
                self.assertFalse(any("Company context" in value for value in paragraphs))
                self.assertIsNone(context["company_context"])
                self.assertIsNone(context["job_snapshot"]["company_context"])

    def test_approved_context_is_snapshotted_in_generated_letter_after_database_reopen(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(f"sqlite:///{(root / 'documents.db').as_posix()}")
            store.migrate()
            store.save_profile(PROFILE)
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "acme", "name": "Acme", "domain": "acme.example",
                })
                upsert(connection, m.jobs, {
                    "id": "job-context", "company_id": "acme", "requisition": "REQ-1",
                    "title": "Systems Administrator",
                    "description": "Responsibilities:\nMaintain Python systems.",
                    "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": {"required_skills": ["Python"]},
                })
                upsert(connection, m.routes, {
                    "id": "route-context", "job_id": "job-context", "company_id": "acme",
                    "provider": "rss", "tenant": "acme", "requisition": "REQ-1",
                    "url": "https://careers.acme.example/jobs/1",
                })
            source = upsert_company_job_source(
                store, company_id="acme", provider="rss", tenant_identifier="acme",
                career_url="https://careers.acme.example/jobs",
                feed_url="https://careers.acme.example/jobs.xml",
                collection_strategy="RSS", confidence=0.90,
            )
            with store.engine.begin() as connection:
                upsert(connection, m.postings, {
                    "id": "job-context-posting", "job_id": "job-context",
                    "source": "company-feed:" + source["id"], "source_job_id": "REQ-1",
                    "source_url": "https://careers.acme.example/jobs.xml",
                    "application_url": "https://careers.acme.example/jobs/1",
                    "raw": {"id": "REQ-1"}, "fetched_at": "2026-10-08T00:00:00Z",
                })
            record_company_domain(store, "acme", "acme.example",
                                  "VERIFIED_EXISTING_DOMAIN", ["synthetic verified record"],
                                  confirmed_company_name="Acme")
            confirm_company_name(
                store, "acme", "Acme", profile_id="fixture", job_id="job-context",
            )
            context = save_company_context(
                store, source["id"], text="Acme supports regional infrastructure operations.",
                source_url="https://careers.acme.example/about/company",
                request_id="document-context-save",
            )
            review_company_context(store, context["id"], approved=True,
                                   content_sha256=context["content_sha256"])

            try:
                application_id = prepare(store, "job-context", "fixture", root)
                revised_context = save_company_context(
                    store, source["id"],
                    text="Acme supports regional infrastructure and identity systems.",
                    source_url="https://careers.acme.example/about/company",
                    request_id="document-context-revision",
                )
                review_company_context(store, revised_context["id"], approved=True,
                                       content_sha256=revised_context["content_sha256"])
                regenerated_id = prepare(store, "job-context", "fixture", root)
            finally:
                store.engine.dispose()
            self.assertEqual(regenerated_id, application_id)
            reopened = Store(f"sqlite:///{(root / 'documents.db').as_posix()}")
            try:
                documents = application_documents(reopened, application_id, root)
            finally:
                reopened.engine.dispose()

        letters = {row["version"]: row for row in documents if row["kind"] == "cover-letter"}
        self.assertEqual(set(letters), {1, 2})
        previous, letter = letters[1], letters[2]
        self.assertEqual(previous["generation_context"]["company_context"]["id"], context["id"])
        self.assertEqual(previous["generation_context"]["job_snapshot"]["company_context"]["source_url"],
                         context["source_url"])
        self.assertIn("Acme supports regional infrastructure operations.", previous["preview_text"])
        self.assertEqual(letter["generation_context"]["company_context"]["id"], revised_context["id"])
        self.assertEqual(letter["generation_context"]["job_snapshot"]["company_context"]["source_url"],
                         context["source_url"])
        self.assertIn("Company context (USER_PROVIDED; CONTENT UNVERIFIED; SOURCE IDENTITY VERIFIED; reviewed by you; source:",
                      letter["preview_text"])
        self.assertIn("Acme supports regional infrastructure and identity systems.", letter["preview_text"])
        self.assertIsNone(letter["preview_error"])

    def test_generated_context_rejection_profile_scope_precedence_and_caller_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(f"sqlite:///{(root / 'documents.db').as_posix()}")
            try:
                store.migrate()
                profile = copy.deepcopy(PROFILE)
                profile_version = store.save_profile(profile)
                other = copy.deepcopy(PROFILE)
                other["id"] = "other"
                other["name"] = "Other Fixture"
                other["email"] = "other@example.test"
                store.save_profile(other)
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {
                        "id": "acme", "name": "Acme", "domain": "acme.example",
                    })
                    upsert(connection, m.jobs, {
                        "id": "job-generated-scope", "company_id": "acme",
                        "requisition": "REQ-SCOPE", "title": "Systems Administrator",
                        "description": "Responsibilities:\nMaintain Python systems.",
                        "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                        "attributes": {"required_skills": ["Python"]},
                    })
                source = upsert_company_job_source(
                    store, company_id="acme", provider="rss", tenant_identifier="acme",
                    career_url="https://careers.acme.example/jobs",
                    feed_url="https://careers.acme.example/jobs.xml",
                    collection_strategy="RSS", confidence=0.90,
                )
                with store.engine.begin() as connection:
                    upsert(connection, m.postings, {
                        "id": "generated-scope-posting", "job_id": "job-generated-scope",
                        "source": "company-feed:" + source["id"],
                        "source_job_id": "REQ-SCOPE",
                        "source_url": "https://careers.acme.example/jobs.xml",
                        "application_url": "https://careers.acme.example/jobs/1",
                        "raw": {"id": "REQ-SCOPE"},
                        "fetched_at": "2026-12-20T00:00:00Z",
                    })
                record_company_domain(
                    store, "acme", "acme.example", "VERIFIED_EXISTING_DOMAIN",
                    ["synthetic verified record"], confirmed_company_name="Acme",
                )

                class SyntheticClient:
                    def get(self, url):
                        request = httpx.Request("GET", url)
                        return httpx.Response(
                            200, content=b"Acme builds regional infrastructure.",
                            headers={"content-type": "text/plain"}, request=request,
                        )

                def summarize(_evidence):
                    return {
                        "company_name": "Acme", "industry": "Regional infrastructure",
                        "summary": "Acme builds regional infrastructure.",
                        "key_signals": ["Regional infrastructure"],
                    }

                rejected = refresh_company_context(
                    store, source["id"], profile_id="fixture",
                    expected_profile_version=profile_version, expected_revision=0,
                    request_id="scope-generated-rejected",
                    source_url="https://careers.acme.example/about",
                    summarize=summarize, client=SyntheticClient(),
                )
                review_generated_company_context(
                    store, rejected["id"], profile_id="fixture",
                    company_source_id=source["id"], approved=False,
                    content_sha256=rejected["content_sha256"],
                )
                self.assertIsNone(approved_generated_company_context(
                    store, source["id"], "fixture",
                ))
                self.assertIsNone(approved_company_context_for_job(
                    store, "job-generated-scope", "acme", "fixture",
                ))

                accepted = refresh_company_context(
                    store, source["id"], profile_id="fixture",
                    expected_profile_version=profile_version, expected_revision=1,
                    request_id="scope-generated-accepted",
                    source_url="https://careers.acme.example/about",
                    summarize=summarize, client=SyntheticClient(),
                )
                review_generated_company_context(
                    store, accepted["id"], profile_id="fixture",
                    company_source_id=source["id"], approved=True,
                    content_sha256=accepted["content_sha256"],
                )
                selected = approved_company_context_for_job(
                    store, "job-generated-scope", "acme", "fixture",
                )
                self.assertEqual(selected["id"], accepted["id"])
                self.assertEqual(selected["content_origin"], "GENERATED")
                self.assertIsNone(approved_company_context_for_job(
                    store, "job-generated-scope", "acme", "other",
                ))

                letter_job = {
                    "title": "Systems Administrator", "company": "Acme",
                    "skills": ["Python"],
                    "description": "Responsibilities:\nMaintain Python systems.",
                    "attributes": {
                        "required_skills": ["Python"],
                        "approved_company_context": copy.deepcopy(selected),
                    },
                }
                before_job = copy.deepcopy(letter_job)
                paragraphs, letter_context = build_cover_letter(
                    profile, letter_job, profile["facts"],
                )
                self.assertEqual(letter_job, before_job)
                self.assertNotIn(
                    "rendered_content",
                    letter_job["attributes"]["approved_company_context"],
                )
                self.assertEqual(letter_context["company_context"], selected)
                self.assertNotIn("rendered_content", letter_context["company_context"])
                self.assertEqual(
                    letter_context["job_snapshot"]["company_context"], selected,
                )
                self.assertTrue(any(
                    "AI-GENERATED; SOURCE-GROUNDED" in value for value in paragraphs
                ))

                time.sleep(0.01)
                user_context = save_company_context(
                    store, source["id"],
                    text="Acme user-provided newer context.",
                    source_url="https://careers.acme.example/user",
                    request_id="scope-user-newer",
                )
                user_context = review_company_context(
                    store, user_context["id"], approved=True,
                    content_sha256=user_context["content_sha256"],
                    company_source_id=source["id"],
                )
                selected = approved_company_context_for_job(
                    store, "job-generated-scope", "acme", "fixture",
                )
                self.assertEqual(selected["id"], user_context["id"])
                self.assertEqual(selected["content_origin"], "USER_PROVIDED")

                time.sleep(0.01)
                newer_generated = refresh_company_context(
                    store, source["id"], profile_id="fixture",
                    expected_profile_version=profile_version, expected_revision=2,
                    request_id="scope-generated-newer",
                    source_url="https://careers.acme.example/about",
                    summarize=lambda _evidence: {
                        "company_name": "Acme", "industry": "Regional infrastructure",
                        "summary": "Acme builds regional infrastructure.",
                        "key_signals": ["Regional infrastructure"],
                    },
                    client=SyntheticClient(),
                )
                review_generated_company_context(
                    store, newer_generated["id"], profile_id="fixture",
                    company_source_id=source["id"], approved=True,
                    content_sha256=newer_generated["content_sha256"],
                )
                selected = approved_company_context_for_job(
                    store, "job-generated-scope", "acme", "fixture",
                )
                self.assertEqual(selected["id"], newer_generated["id"])
                self.assertEqual(selected["content_origin"], "GENERATED")
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
