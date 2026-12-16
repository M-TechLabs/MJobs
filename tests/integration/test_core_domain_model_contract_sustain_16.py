"""Durable contract for every literal MJ-REQ-015 core domain concept."""
from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.manual_auth import _resolve_auth_attempt
from services.documents.private_storage import create_private_directory
from services.discovery.search_profiles import (
    FixtureSearchUnavailable,
    get_fixture_search_profile,
    save_search_profile,
)
from tests.integration.test_spine import PROFILE


STAMP = "2026-10-24T00:00:00+00:00"
APPLICATION_ID = "a" * 64
ATTEMPT_ID = "b" * 32


class CoreDomainModelContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-core-domain-")
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'domain.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        other = copy.deepcopy(PROFILE)
        other.update(id="other-profile", name="Other Profile", email="other@example.test")
        self.store.save_profile(other)
        self.profile_version = self.store.profile("fixture")["version"]

        save_search_profile(self.store, {
            "id": "search-one",
            "profile_id": "fixture",
            "name": "Fixture search",
            "enabled": True,
            "include_titles": ["Data Engineer"],
            "source_ids": [],
            "scheduler": {"enabled": True, "interval_seconds": 900},
        })
        self._insert_relational_graph()
        create_private_directory(self.root / APPLICATION_ID / "browser-profile", create_parents=True)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _insert_relational_graph(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company-one", name="Example Systems Inc.", domain="example.test"))
            connection.execute(m.company_aliases.insert().values(
                id="alias-one", company_id="company-one", alias="Example Systems",
                normalized_alias="example systems", alias_type="SOURCE", confidence=1.0,
                verified=True, source="fixture", evidence={}, created_at=STAMP))
            connection.execute(m.company_domains.insert().values(
                id="domain-one", company_id="company-one", domain="example.test",
                confidence=1.0, verified=True, verification_method="FIXTURE",
                first_seen_at=STAMP, last_verified_at=STAMP, evidence={}))
            connection.execute(m.job_sources.insert().values(
                id="source-one", provider="mock-ats", tenant="example",
                name="Example Systems fixture", enabled=True, strategy="PUBLIC_JSON",
                capabilities=["DISCOVERY", "APPLICATION_REDIRECT"], poll_interval=900,
                concurrency=1, request_timeout=5, rate_limit=30, jitter_seconds=0,
                consecutive_failures=0, health_status="HEALTHY", jobs_seen=2))
            connection.execute(m.company_sources.insert().values(
                id="company-source-one", company_id="company-one", provider="mock-ats",
                tenant="example", endpoint="http://127.0.0.1/ats/example/jobs",
                career_url="http://127.0.0.1/company/careers",
                discovered_automatically=False, origin="FIXTURE",
                collection_strategy="PUBLIC_JSON", confidence=1.0, enabled=True,
                priority="NORMAL", collector_source_id="source-one"))
            connection.execute(m.jobs.insert().values(
                id="job-one", company_id="company-one", requisition="A",
                title="Python Developer", description="Synthetic fixture role",
                skills=["Python"], location="United States", remote_type="REMOTE",
                attributes={"source_id": "source-one"}))
            connection.execute(m.postings.insert().values(
                id="posting-one", job_id="job-one", source="mock-ats",
                source_job_id="employer-A",
                source_url="http://127.0.0.1/ats/example/jobs",
                application_url="http://127.0.0.1/ats/apply/A",
                raw={"fixture": True}, fetched_at=STAMP))
            connection.execute(m.routes.insert().values(
                id="route-one", job_id="job-one", company_id="company-one",
                provider="mock-ats", tenant="example", requisition="A",
                url="http://127.0.0.1/ats/apply/A"))
            connection.execute(m.matches.insert().values(
                id="match-one", job_id="job-one", profile_id="fixture",
                profile_version=self.profile_version, score=100.0,
                missing=[], components={"fixture": True}))
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID, job_id="job-one", route_id="route-one",
                profile_id="fixture", profile_version=self.profile_version,
                state="AUTH_REQUIRED", target="MOCK", fact_ids=["python"],
                trace=["AUTH_REQUIRED"], document_version=1,
                created_at=STAMP))
            connection.execute(m.documents.insert().values(
                id="document-one", application_id=APPLICATION_ID, kind="resume",
                version=1, profile_version=self.profile_version,
                files={"pdf": "resume.pdf"}, fact_ids=["python"],
                sha256={"pdf": "a" * 64}, template="fixture-v1",
                created_at=STAMP, generation_context={"fixture": True}))
            connection.execute(m.attempts.insert().values(
                id=ATTEMPT_ID, application_id=APPLICATION_ID,
                state="AUTH_REQUIRED", steps=["NAVIGATE:COMPLETED"],
                started_at=STAMP))
            connection.execute(m.operations.insert().values(
                id="operation-one", kind="APPLY_MOCK", entity_id=APPLICATION_ID,
                params={"submit": False}, state="BLOCKED", error="AUTH_REQUIRED",
                updated_at=STAMP, attempt_count=1, progress=10,
                retry_count=0, recovery_metadata={}, cancel_requested=False))
            connection.execute(m.audit.insert().values(
                id="audit-one", entity_id=APPLICATION_ID,
                action="CORE_DOMAIN_FIXTURE_CREATED", payload={"fixture": True},
                timestamp=STAMP))

    def test_every_literal_concept_has_a_distinct_relation_or_explicit_representation(self):
        relations = {
            "User / CareerProfile": m.profiles,
            "SearchProfile": m.search_profiles,
            "Company": m.companies,
            "CompanyAlias": m.company_aliases,
            "CompanyDomain": m.company_domains,
            "JobSource": m.job_sources,
            "CompanyJobSource": m.company_sources,
            "CanonicalJob": m.jobs,
            "JobPosting": m.postings,
            "ApplicationRoute": m.routes,
            "JobMatch": m.matches,
            "Document": m.documents,
            "Application": m.applications,
            "ApplicationAttempt": m.attempts,
            "WorkerOperation": m.operations,
            "AuditEvent": m.audit,
        }
        explicit = {
            "AnswerBankEntry": (m.profile_versions.name, "answers"),
            "BrowserProfile": (m.attempts.name, "application-owned browser-profile"),
            "AutomationRule": (m.search_profiles.name, "criteria.scheduler"),
        }

        self.assertEqual(len(relations), 16)
        self.assertEqual(len({table.name for table in relations.values()}), 16)
        self.assertEqual(set(relations) | set(explicit), {
            "User / CareerProfile", "SearchProfile", "Company", "CompanyAlias",
            "CompanyDomain", "JobSource", "CompanyJobSource", "CanonicalJob",
            "JobPosting", "ApplicationRoute", "JobMatch", "Document",
            "Application", "ApplicationAttempt", "AnswerBankEntry",
            "BrowserProfile", "AutomationRule", "WorkerOperation", "AuditEvent",
        })
        self.assertEqual(m.jobs.name, "canonical_jobs")
        self.assertEqual(m.postings.name, "job_postings")
        self.assertEqual(m.routes.name, "application_routes")
        self.assertEqual(m.matches.name, "job_matches")

    def test_create_read_and_reopen_preserve_ownership_and_explicit_representations(self):
        self.store.engine.dispose()
        reopened = Store(self.database_url)
        try:
            with reopened.engine.connect() as connection:
                profile = connection.execute(select(m.profiles).where(
                    m.profiles.c.id == "fixture")).mappings().one()
                version = connection.execute(select(m.profile_versions).where(
                    m.profile_versions.c.profile_id == "fixture",
                    m.profile_versions.c.version == profile["version"],
                )).mappings().one()
                search = connection.execute(select(m.search_profiles).where(
                    m.search_profiles.c.id == "search-one")).mappings().one()
                company = connection.execute(select(m.companies)).mappings().one()
                alias = connection.execute(select(m.company_aliases)).mappings().one()
                domain = connection.execute(select(m.company_domains)).mappings().one()
                source = connection.execute(select(m.job_sources)).mappings().one()
                company_source = connection.execute(select(m.company_sources)).mappings().one()
                job = connection.execute(select(m.jobs)).mappings().one()
                posting = connection.execute(select(m.postings)).mappings().one()
                route = connection.execute(select(m.routes)).mappings().one()
                match = connection.execute(select(m.matches)).mappings().one()
                application = connection.execute(select(m.applications)).mappings().one()
                document = connection.execute(select(m.documents)).mappings().one()
                attempt = connection.execute(select(m.attempts)).mappings().one()
                operation = connection.execute(select(m.operations).where(
                    m.operations.c.id == "operation-one")).mappings().one()
                audit = connection.execute(select(m.audit).where(
                    m.audit.c.id == "audit-one")).mappings().one()

            self.assertEqual(version["answers"], PROFILE["answers"])
            self.assertEqual(search["profile_id"], profile["id"])
            self.assertEqual(search["criteria"]["scheduler"], {
                "enabled": True, "interval_seconds": 900,
            })
            self.assertEqual(company["id"], "company-one")
            self.assertEqual(alias["company_id"], company["id"])
            self.assertEqual(domain["company_id"], company["id"])
            self.assertEqual(source["id"], "source-one")
            self.assertEqual(company_source["company_id"], company["id"])
            self.assertEqual(company_source["collector_source_id"], source["id"])
            self.assertEqual(job["company_id"], company["id"])
            self.assertEqual(posting["job_id"], job["id"])
            self.assertEqual(route["job_id"], job["id"])
            self.assertEqual(match["job_id"], job["id"])
            self.assertEqual(match["profile_id"], profile["id"])
            self.assertEqual(application["job_id"], job["id"])
            self.assertEqual(application["route_id"], route["id"])
            self.assertEqual(application["profile_id"], profile["id"])
            self.assertEqual(document["application_id"], application["id"])
            self.assertEqual(attempt["application_id"], application["id"])
            self.assertEqual(operation["entity_id"], application["id"])
            self.assertEqual(audit["entity_id"], application["id"])
            self.assertEqual(
                {"job-one", posting["id"], route["id"], match["id"]},
                {"job-one", "posting-one", "route-one", "match-one"},
            )

            resolved = _resolve_auth_attempt(
                reopened, APPLICATION_ID, ATTEMPT_ID, self.root)
            self.assertIsNotNone(resolved)
            # Invalid historical path-like identifiers must remain refused.
            self.assertIsNone(_resolve_auth_attempt(
                reopened, "application-one", ATTEMPT_ID, self.root))
            self.assertIsNone(_resolve_auth_attempt(
                reopened, APPLICATION_ID, "attempt-one", self.root))
            resolved_route, browser_profile = resolved
            self.assertEqual(resolved_route["id"], "route-one")
            self.assertEqual(
                browser_profile,
                (self.root / APPLICATION_ID / "browser-profile").resolve(),
            )
        finally:
            reopened.engine.dispose()

    def test_invalid_references_and_cross_profile_ownership_fail_closed(self):
        invalid_rows = (
            (m.company_aliases, {
                "id": "bad-alias", "company_id": "missing-company", "alias": "Bad",
                "normalized_alias": "bad", "alias_type": "SOURCE", "confidence": 1.0,
                "verified": False, "source": "fixture", "evidence": {},
                "created_at": STAMP,
            }),
            (m.postings, {
                "id": "bad-posting", "job_id": "missing-job", "source": "fixture",
                "source_job_id": "missing", "source_url": "http://127.0.0.1/jobs",
                "application_url": "http://127.0.0.1/apply", "raw": {},
                "fetched_at": STAMP,
            }),
            (m.documents, {
                "id": "bad-document", "application_id": "missing-application",
                "kind": "resume", "version": 1, "profile_version": self.profile_version,
                "files": {}, "fact_ids": [], "sha256": {}, "template": "fixture",
            }),
        )
        for table, values in invalid_rows:
            with self.subTest(table=table.name):
                with self.assertRaises(IntegrityError):
                    with self.store.engine.begin() as connection:
                        connection.execute(table.insert().values(**values))

        with self.assertRaisesRegex(ValueError, "different career profile"):
            save_search_profile(self.store, {
                "id": "search-one", "profile_id": "other-profile",
                "name": "Cross-profile overwrite", "enabled": True,
                "source_ids": [],
                "scheduler": {"enabled": True, "interval_seconds": 900},
            })
        with self.assertRaises(FixtureSearchUnavailable) as raised:
            get_fixture_search_profile(self.store, "search-one", "other-profile")
        self.assertEqual(raised.exception.code, "FIXTURE_SEARCH_NOT_FOUND")
        self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
