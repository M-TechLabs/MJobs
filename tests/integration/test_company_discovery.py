"""Dedicated company-resolution, trigger, and flywheel acceptance."""
from pathlib import Path
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select, text

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.requests import record_discovery_requests
from services.company_discovery.resolution import resolve_company
from services.company_discovery.triggers import queue_company_discovery
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class CompanyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_structured_posting_preserves_publisher_date_and_identifier_literals(self):
        from services.company_discovery.endpoints import (
            parse_structured_html_jobs, structured_employer_observations,
        )

        posted = "2026-12-01T09:30:00-05:00"
        posting = {
            "@context": "https://schema.org", "@type": "JobPosting",
            "identifier": {"@type": "PropertyValue", "value": "source-v1.0"},
            "title": "Example Engineer", "url": "/jobs/source-v1.0",
            "datePosted": posted,
            "hiringOrganization": {"@type": "Organization", "name": "Example Systems",
                                   "url": "/"},
            "potentialAction": {"@type": "ApplyAction", "target": "/apply/source-v1.0"},
        }
        html = '<script type="application/ld+json">' + json.dumps(posting) + '</script>'
        parsed = parse_structured_html_jobs(html, "https://employer.example/careers",
                                            "Example Systems")

        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "source-v1.0")
        self.assertEqual(parsed[0]["date_published"], posted)
        self.assertEqual(parsed[0]["raw_structured_html"]["datePosted"], posted)
        self.assertEqual(parsed[0]["raw_structured_html"]["identifier"]["value"], "source-v1.0")
        observations = structured_employer_observations(
            parsed, "https://employer.example/careers", "Example Systems")
        self.assertEqual(observations, [{
            "posting_id": "source-v1.0",
            "hiring_organization_name": "Example Systems",
            "hiring_organization_url": "https://employer.example/",
            "date_posted": posted,
        }])
        self.assertNotIn("raw_structured_html", observations[0])

        for page_url, detail_url, employer_url, application_url in (
            ("https://employer.example/careers", "https://employer.example:443/jobs/42",
             "https://employer.example:443/about", "https://employer.example:443/apply/42"),
            ("https://employer.example:443/careers", "https://employer.example/jobs/42",
             "https://employer.example/about", "https://employer.example/apply/42"),
        ):
            with self.subTest(page_url=page_url):
                equivalent_posting = {
                    **posting, "url": detail_url,
                    "hiringOrganization": {"@type": "Organization", "name": "Example Systems",
                                           "url": employer_url},
                    "potentialAction": {"@type": "ApplyAction", "target": application_url},
                }
                equivalent_html = '<script type="application/ld+json">' + json.dumps(
                    equivalent_posting) + '</script>'
                equivalent = parse_structured_html_jobs(
                    equivalent_html, page_url, "Example Systems",
                )
                self.assertEqual(len(equivalent), 1)
                self.assertEqual(len(structured_employer_observations(
                    equivalent, page_url, "Example Systems",
                )), 1)

        page_url = "https://employer.example:8443/careers"
        different_ports = (
            ("https://employer.example:8444/jobs/42", page_url, page_url + "/apply/42",
             "COMPANY_STRUCTURED_HTML_CROSS_ORIGIN"),
            (page_url + "/jobs/42", "https://employer.example:8444/about",
             page_url + "/apply/42", "COMPANY_STRUCTURED_HTML_EMPLOYER_INVALID"),
            (page_url + "/jobs/42", page_url + "/about",
             "https://employer.example:8444/apply/42", "COMPANY_STRUCTURED_HTML_APPLY_ROUTE_INVALID"),
        )
        for detail_url, employer_url, application_url, error in different_ports:
            with self.subTest(error=error):
                different_port_posting = {
                    **posting, "url": detail_url,
                    "hiringOrganization": {"@type": "Organization", "name": "Example Systems",
                                           "url": employer_url},
                    "potentialAction": {"@type": "ApplyAction", "target": application_url},
                }
                different_port_html = '<script type="application/ld+json">' + json.dumps(
                    different_port_posting) + '</script>'
                with self.assertRaisesRegex(ValueError, error):
                    parse_structured_html_jobs(
                        different_port_html, page_url, "Example Systems",
                    )
        self.assertEqual(structured_employer_observations([{
            "id": "source-v1.0",
            "raw_structured_html": {"hiringOrganization": {
                "name": "Example Systems", "url": "https://employer.example:444/about",
            }},
        }], "https://employer.example/careers", "Example Systems"), [])

    def _personal_origin_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        url = f"sqlite:///{(Path(directory.name) / 'origin.db').as_posix()}"
        store = Store(url)
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(PROFILE)
        store.save_profile({**PROFILE, "id": "unassociated-profile", "name": "Other Fixture",
                            "email": "other@example.test"})
        return store, url

    def test_resolver_returns_identity_confidence_and_evidence(self):
        candidate = {
            "company_name": "Example Systems Inc.",
            "company_website": "https://example.test/company",
            "application_url": "https://careers.example.test/jobs/123",
        }
        first = resolve_company(self.store, candidate)
        self.assertTrue(first["is_new"])
        self.assertEqual(first["company_id"], identity(candidate["company_website"]))
        self.assertEqual(first["confidence"], 0.45)
        self.assertEqual(first["evidence"], ["CANDIDATE_DOMAIN_UNVERIFIED"])
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": first["company_id"],
                "name": "Example Systems Inc.",
                "domain": candidate["company_website"],
            })
        second = resolve_company(self.store, candidate)
        self.assertFalse(second["is_new"])
        self.assertEqual(second["company_id"], first["company_id"])
        self.assertIn("NORMALIZED_NAME_EXACT", second["evidence"])
        self.assertNotIn("OFFICIAL_DOMAIN_EXACT", second["evidence"])

    def test_aggregator_domain_does_not_establish_company_identity(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "known-company", "name": "Known Corporation",
                "domain": "https://linkedin.com/company/known",
            })
        result = resolve_company(self.store, {
            "company_name": "Different Employer",
            "company_website": "https://linkedin.com/company/different",
        })
        self.assertTrue(result["is_new"])
        self.assertNotEqual(result["company_id"], "known-company")
        self.assertEqual(result["confidence"], 0.45)
        self.assertEqual(result["evidence"], ["UNTRUSTED_AGGREGATOR_DOMAIN"])

    def test_resolver_matches_only_a_persisted_verified_company_domain(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "verified-company", "name": "Acme Holdings", "domain": "",
            })
            try:
                connection.execute(text("""
                    INSERT INTO company_domains
                        (id, company_id, domain, confidence, verified, verification_method,
                         first_seen_at, last_verified_at, evidence)
                    VALUES
                        ('verified-domain', 'verified-company', 'acme.example', 0.99, 1,
                         'FIRST_PARTY_CAREER_LINK', '2026-10-01T00:00:00Z',
                         '2026-10-01T00:00:00Z', '[]')
                """))
            except Exception as failure:
                self.fail(f"verified company domain should be persistable: {failure}")
        result = resolve_company(self.store, {
            "company_name": "Acme Holdings",
            "application_url": "https://careers.acme.example/jobs",
        })
        self.assertFalse(result["is_new"])
        self.assertEqual(result["company_id"], "verified-company")
        self.assertIn("VERIFIED_DOMAIN_MATCH", result["evidence"])

    def test_resolver_uses_a_verified_company_alias(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "alias-company", "name": "Acme Holdings", "domain": "",
            })
            try:
                connection.execute(text("""
                    INSERT INTO company_aliases
                        (id, company_id, alias, normalized_alias, alias_type, confidence,
                         verified, source, evidence, created_at)
                    VALUES
                        ('alias-acme', 'alias-company', 'Acme Data Labs', 'acme data labs',
                         'BRAND', 0.93, 1, 'OFFICIAL_CAREER_PAGE',
                         '["verified company page"]', '2026-10-01T00:00:00Z')
                """))
            except Exception as failure:
                self.fail(f"verified company alias should be persistable: {failure}")
        result = resolve_company(self.store, {"company_name": "Acme Data Labs"})
        self.assertFalse(result["is_new"])
        self.assertEqual(result["company_id"], "alias-company")
        self.assertEqual(result["confidence"], 0.93)
        self.assertIn("VERIFIED_ALIAS_EXACT", result["evidence"])

    def test_domain_evidence_promotes_candidate_without_later_downgrade(self):
        from services.company_discovery.domains import record_company_domain, resolve_official_domain

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "promoted-company", "name": "Promoted Co", "domain": "",
            })
        candidate = record_company_domain(self.store, "promoted-company", "https://www.promoted.example/jobs")
        self.assertFalse(candidate["verified"])
        verified = record_company_domain(
            self.store, "promoted-company", "promoted.example", "FIRST_PARTY_JOB_LINK", ["first-party URL"]
        )
        self.assertTrue(verified["verified"])
        retained = record_company_domain(self.store, "promoted-company", "promoted.example")
        self.assertTrue(retained["verified"])
        self.assertEqual(retained["last_verified_at"], verified["last_verified_at"])
        winner = resolve_official_domain([
            {"domain": "linkedin.com/company/promoted", "method": "FIRST_PARTY_JOB_LINK"},
            {"domain": "promoted.example", "method": "FIRST_PARTY_JOB_LINK", "evidence": ["job link"]},
            {"domain": "search.example", "method": "CONFIGURED_WEB_SEARCH"},
        ])
        self.assertEqual(winner["status"], "VERIFIED")
        self.assertEqual(winner["domain"], "promoted.example")

    def test_domain_resolver_preserves_equal_rank_ambiguity(self):
        from services.company_discovery.domains import resolve_official_domain

        result = resolve_official_domain([
            {"domain": "one.example", "method": "ATS_COMPANY_METADATA"},
            {"domain": "two.example", "method": "ATS_COMPANY_METADATA"},
        ])
        self.assertEqual(result["status"], "AMBIGUOUS")
        self.assertEqual(result["candidates"], ["one.example", "two.example"])

    def test_domain_resolver_prefers_first_party_job_link_to_verified_existing_domain(self):
        from services.company_discovery.domains import resolve_official_domain

        result = resolve_official_domain([
            {"domain": "existing.example", "method": "VERIFIED_EXISTING_DOMAIN"},
            {"domain": "employer.example", "method": "FIRST_PARTY_JOB_LINK"},
        ])

        self.assertEqual(result["status"], "VERIFIED")
        self.assertEqual(result["domain"], "employer.example")
        self.assertEqual(result["method"], "FIRST_PARTY_JOB_LINK")

    def test_discovery_reuses_verified_existing_domain_before_optional_search(self):
        from types import SimpleNamespace
        from services.company_discovery.domains import record_company_domain
        from services.company_discovery.flywheel import discover_company_source

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "known-employer", "name": "Employer Example", "domain": "",
            })
        record_company_domain(
            self.store, "known-employer", "employer.example", "FIRST_PARTY_JOB_LINK",
            ["verified first-party careers posting"],
        )
        origin = "https://employer.example"

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                self.urls.append(url)
                pages = {
                    origin + "/": SimpleNamespace(
                        url=origin + "/", text='<h1>Employer Example</h1><a href="/careers">Careers</a>',
                    ),
                    origin + "/careers": SimpleNamespace(
                        url=origin + "/careers",
                        text='<a data-provider="mock-ats" data-tenant="employer" href="/ats/jobs">Jobs</a>',
                    ),
                }
                if url == origin + "/ats/jobs":
                    return SimpleNamespace(url=url, json=lambda: {"jobs": []})
                if url.rstrip("/") == origin:
                    url = origin + "/"
                return pages[url]

        class SearchProvider:
            provider_id = "must-not-run"

            def search(self, query, *, limit):
                raise AssertionError("verified stored domain must precede web search")

        client = FixtureTransport()
        result = discover_company_source(
            self.store, {"company_name": "Employer Example"}, client,
            search_provider=SearchProvider(),
        )

        self.assertEqual(result["company"]["company_id"], "known-employer")
        self.assertEqual(result["provider"], "mock-ats")
        self.assertEqual(client.urls[0], origin)

    def test_company_domain_normalization_rejects_private_ip_literals(self):
        from services.company_discovery.domains import normalize_domain

        for value in ("http://127.0.0.1/admin", "http://10.0.0.8", "http://169.254.169.254/latest"):
            with self.subTest(value=value):
                self.assertEqual(normalize_domain(value), "")

    def test_alias_evidence_does_not_downgrade_verified_alias(self):
        from services.company_discovery.aliases import record_company_alias

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "alias-retained", "name": "Canonical Co", "domain": "",
            })
        verified = record_company_alias(
            self.store, "alias-retained", "C.C.", alias_type="ABBREVIATION", verified=True,
            source="OFFICIAL_CAREER_PAGE", evidence=["official page"], confidence=0.93,
        )
        retained = record_company_alias(self.store, "alias-retained", "C.C.", verified=False)
        self.assertTrue(retained["verified"])
        self.assertEqual(retained["confidence"], verified["confidence"])

    def test_current_company_name_alias_requires_exact_confirmation(self):
        from services.company_discovery.aliases import record_company_alias

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "confirmed-name", "name": "Exact Employer", "domain": "",
            })
        with self.assertRaisesRegex(ValueError, "COMPANY_ALIAS_NAME_CONFIRMATION_REQUIRED"):
            record_company_alias(self.store, "confirmed-name", "Exact Employer", verified=True)
        with self.assertRaisesRegex(ValueError, "COMPANY_ALIAS_NAME_CONFIRMATION_REQUIRED"):
            record_company_alias(self.store, "confirmed-name", "Exact Employer", verified=True,
                                 confirmed_company_name="Renamed Employer")
        accepted = record_company_alias(
            self.store, "confirmed-name", "Exact Employer", verified=True,
            confirmed_company_name="Exact Employer",
        )
        self.assertTrue(accepted["verified"])

    def test_trigger_is_durable_and_idempotent(self):
        candidate = {
            "company_name": "Example Systems Inc.",
            "company_website": "http://127.0.0.1:8090/company",
        }
        first = queue_company_discovery(
            self.store, candidate, "PREVIOUSLY_UNSEEN_COMPANY", "fixture"
        )
        second = queue_company_discovery(
            self.store, candidate, "PREVIOUSLY_UNSEEN_COMPANY", "fixture"
        )
        self.assertEqual(first["operation_id"], second["operation_id"])
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == first["operation_id"]
            )).mappings().one()
        self.assertEqual(row["kind"], "COMPANY_DISCOVER")
        self.assertEqual(row["params"]["trigger_reason"], "PREVIOUSLY_UNSEEN_COMPANY")
        self.assertEqual(
            row["params"]["candidate"]["trigger_evidence"],
            ["PREVIOUSLY_UNSEEN_COMPANY"],
        )

    def test_durable_company_operation_enrolls_source_and_immediately_imports_employer_only_job(self):
        with fixture_server() as origin:
            candidate = {
                "company_name": "Example Systems Inc.",
                "company_website": origin + "/company",
                "application_url": origin + "/board/apply/A",
            }
            queued = queue_company_discovery(
                self.store, candidate, "PREVIOUSLY_UNSEEN_COMPANY", "fixture"
            )
            environment = {
                "MJOBS_DATABASE_URL": self.url,
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }
            with patch.dict(os.environ, environment, clear=False):
                result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED")
        jobs = self.store.jobs("fixture")
        self.assertEqual({row["requisition"] for row in jobs}, {"A", "B"})
        self.assertEqual(self.store.count("company_job_sources"), 1)
        with self.store.engine.connect() as connection:
            source = dict(connection.execute(select(m.company_sources)).mappings().one())
        self.assertTrue(source["discovered_automatically"])
        self.assertEqual(next(row for row in jobs if row["requisition"] == "B")["match_score"], 100)
        with self.store.engine.connect() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED")).mappings().one()
        self.assertEqual(event["payload"].get("company_source_id"), source["id"])

    def test_durable_company_feed_operation_does_not_run_mock_board_discovery(self):
        with fixture_server() as origin:
            queued = queue_company_discovery(
                self.store,
                {"company_name": "Employer Example", "company_website": origin + "/company"},
                "PREVIOUSLY_UNSEEN_COMPANY", profile_id="fixture",
            )
            environment = {
                "MJOBS_DATABASE_URL": self.url,
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }
            with patch.dict(os.environ, environment, clear=False):
                with patch("workers.tasks.discover_company_source", return_value={
                    "provider": "rss", "jobs_imported": 2,
                }) as feed_discovery, patch("workers.tasks.discover") as mock_board_discovery:
                    result = execute_operation(queued["operation_id"])

        self.assertEqual(result["status"], "COMPLETED")
        feed_discovery.assert_called_once()
        mock_board_discovery.assert_not_called()

    def test_feed_source_is_not_marked_successful_when_job_import_fails(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text='<a href="/careers">Careers</a>'),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<link rel="alternate" type="application/rss+xml" href="/careers/jobs.xml">',
            ),
            origin + "/careers/jobs.xml": SimpleNamespace(
                url=origin + "/careers/jobs.xml",
                text='<rss><channel><item><guid>job-1</guid><title>Network Admin</title>'
                     '<link>/jobs/1</link></item></channel></rss>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                return pages[url]

        candidate = {"company_name": "Employer Example", "company_website": origin + "/"}
        discover_company_source(self.store, candidate, FixtureTransport())
        with self.store.engine.connect() as connection:
            initial_success = connection.execute(select(m.company_sources.c.last_success).where(
                m.company_sources.c.provider == "rss"
            )).scalar_one()

        with patch("services.discovery.company_feed.import_company_feed_jobs",
                   side_effect=RuntimeError("storage unavailable")):
            with self.assertRaisesRegex(RuntimeError, "storage unavailable"):
                discover_company_source(self.store, candidate, FixtureTransport())

        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.provider == "rss"
            )).mappings().one()
        self.assertEqual(source["last_success"], initial_success)

        # A failed refresh of the enrolled feed must not disappear from history.
        original_get = FixtureTransport.get
        def failing_feed(client, url):
            if url.endswith('/jobs.xml'):
                import httpx
                raise httpx.ReadTimeout('Synthetic feed outage')
            return original_get(client, url)
        with patch.object(FixtureTransport, 'get', failing_feed):
            with self.assertRaises(ValueError):
                discover_company_source(self.store, candidate, FixtureTransport())
        with self.store.engine.connect() as connection:
            from services.company_discovery.quality import company_source_quality
            quality = company_source_quality(connection, source)
        self.assertEqual(quality['components']['availability'], 0)
        self.assertEqual(quality['components']['historical_uptime'], 50)

    def test_career_discovery_finds_navigation_link_without_rel_careers_marker(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(
                url=origin + "/",
                text='<header><nav><a href="/careers">Jobs and Careers</a></nav></header>',
            ),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<main><a data-provider="mock-ats" data-tenant="employer" href="/ats/jobs">Open roles</a></main>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                self.urls.append(url)
                if url == origin + "/ats/jobs":
                    return SimpleNamespace(url=url, json=lambda: {"jobs": []})
                return pages[url]

        client = FixtureTransport()
        try:
            result = discover_company_source(self.store, {
                "company_name": "Employer Example",
                "company_website": origin + "/",
            }, client)
        except ValueError as failure:
            self.fail(f"career navigation link should be discovered: {failure}")
        self.assertEqual(result["careers_url"], origin + "/careers")
        self.assertEqual(result["provider"], "mock-ats")
        self.assertIn(origin + "/careers", client.urls)

    def test_first_party_rss_endpoint_is_validated_and_enrolled_automatically(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(
                url=origin + "/",
                text='<h1>Employer Example</h1><a href="/careers">Careers</a>',
            ),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<link rel="alternate" type="application/rss+xml" href="/careers/jobs.xml">',
            ),
            origin + "/careers/jobs.xml": SimpleNamespace(
                url=origin + "/careers/jobs.xml",
                text='<rss version="2.0"><channel><item><guid>job-1</guid><title>Network Administrator</title><link>/careers/job-1</link></item></channel></rss>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                self.urls.append(url)
                return pages[url]

        client = FixtureTransport()
        result = discover_company_source(self.store, {
            "company_name": "Employer Example", "company_website": origin + "/",
        }, client)
        self.assertEqual(result["endpoint"], origin + "/careers/jobs.xml")
        self.assertEqual(result["jobs_enumerated"], 1)
        self.assertEqual(result["jobs_imported"], 1)
        self.assertEqual(client.urls[-1], origin + "/careers/jobs.xml")
        self.assertEqual({row["requisition"] for row in self.store.jobs()}, {"job-1"})
        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == result["company_source_id"]
            )).mappings().one()
            company_domain = connection.execute(select(m.company_domains).where(
                m.company_domains.c.company_id == result["company"]["company_id"]
            )).mappings().one_or_none()
        self.assertEqual(source["provider"], "rss")
        self.assertEqual(source["feed_url"], origin + "/careers/jobs.xml")
        self.assertEqual(source["collection_strategy"], "RSS")
        self.assertTrue(source["discovered_automatically"])
        self.assertIsNotNone(company_domain)
        self.assertEqual(company_domain["domain"], "employer.example")
        with self.store.engine.connect() as connection:
            event = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED")).mappings().one()
        self.assertEqual(event["payload"].get("company_source_id"), source["id"])

    def test_first_party_feed_jobs_enter_the_canonical_job_and_match_pipeline(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(
                url=origin + "/", text='<h1>Employer Example</h1><a href="/careers">Careers</a>',
            ),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<link rel="alternate" type="application/rss+xml" href="/careers/jobs.xml">',
            ),
            origin + "/careers/jobs.xml": SimpleNamespace(
                url=origin + "/careers/jobs.xml",
                text='<rss version="2.0"><channel>'
                     '<item><guid>python-role</guid><title>Python Developer</title>'
                     '<description>Python and SQL engineering</description><link>/jobs/python</link></item>'
                     '<item><guid>support-role</guid><title>Customer Support Specialist</title>'
                     '<description>Customer support operations</description><link>/jobs/support</link></item>'
                     '<item><guid>unsafe-role</guid><title>Unsafe Link Job</title>'
                     '<description>Should be rejected</description><link>javascript:alert(1)</link></item>'
                     '</channel></rss>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                return pages[url]

        result = discover_company_source(self.store, {
            "company_name": "Employer Example", "company_website": origin + "/",
        }, FixtureTransport(), profile_id="fixture")
        repeated = discover_company_source(self.store, {
            "company_name": "Employer Example", "company_website": origin + "/",
        }, FixtureTransport(), profile_id="fixture")

        jobs = self.store.jobs("fixture")
        self.assertEqual(result["jobs_enumerated"], 3)
        self.assertEqual(result["jobs_imported"], 2)
        self.assertEqual(repeated["jobs_imported"], 2)
        self.assertEqual({job["requisition"] for job in jobs}, {"python-role", "support-role"})
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        self.assertEqual(self.store.count("job_postings"), 2)
        python_job = next(job for job in jobs if job["requisition"] == "python-role")
        self.assertEqual(python_job["application_url"], origin + "/jobs/python")
        self.assertEqual(python_job["match_score"], 100)
        self.assertEqual(python_job["provider"], "rss")

    def test_optional_search_provider_supplies_only_a_bounded_site_candidate(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/directory": SimpleNamespace(
                url=origin + "/directory", text="<main>Employer Example open job listings</main>"
            ),
            origin + "/": SimpleNamespace(
                url=origin + "/",
                text='<h1>Employer Example</h1><header><a href="/careers">Careers</a></header>',
            ),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<a data-provider="mock-ats" data-tenant="employer" href="/ats/jobs">Open roles</a>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                if url == origin + "/ats/jobs":
                    return SimpleNamespace(url=url, json=lambda: {"jobs": []})
                return pages[url]

        class SearchProvider:
            provider_id = "fixture-search"

            def search(self, query, *, limit):
                return [
                    {"url": origin + "/directory", "title": "Employer careers listing", "snippet": "Open roles"},
                    {"url": origin + "/", "title": "Employer Careers", "snippet": "Open roles"},
                ]

        result = discover_company_source(self.store, {"company_name": "Employer Example"},
                                         FixtureTransport(), search_provider=SearchProvider())
        self.assertEqual(result["provider"], "mock-ats")
        self.assertEqual(result["jobs_enumerated"], 0)

    def test_search_site_origin_is_bound_to_successful_source_and_profile_view(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        selected_url = "https://employer.example/company?search-secret=1#ignored"
        origin = "https://employer.example"
        pages = {
            selected_url: SimpleNamespace(url=selected_url, text=
                '<h1>Employer Example</h1><a href="/careers">Careers</a>'),
            origin + "/careers": SimpleNamespace(url=origin + "/careers", text=
                '<link rel="alternate" type="application/rss+xml" href="/careers/jobs.xml">'),
            origin + "/careers/jobs.xml": SimpleNamespace(url=origin + "/careers/jobs.xml", text=
                "<rss><channel></channel></rss>"),
        }

        class SearchProvider:
            provider_id = "untrusted-provider-label"

            def search(self, query, *, limit):
                return [{"url": selected_url, "title": "private title", "snippet": "private snippet"}]

        class MockPublicTransport:
            bounded_redirects = True
            fixture_only = False

            def __init__(self):
                self.requests = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                parsed = urlsplit(url)
                return parsed.scheme == "https" and parsed.hostname == "employer.example"

            def get(self, url):
                self.requests.append(url)
                return pages[url]

        client = MockPublicTransport()
        company = {"company_id": "search-origin-company", "name": "Employer Example",
                   "domain": "employer.example", "is_new": False, "confidence": 0.99,
                   "evidence": ["VERIFIED_DOMAIN_MATCH"]}
        store, personal_url = self._personal_origin_store()
        synthetic_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("services.company_discovery.flywheel.resolve_public_company", return_value=company), \
                patch("services.company_discovery.fetch_policy.socket.getaddrinfo", return_value=synthetic_dns):
            result = discover_company_source(store, {"company_name": "Employer Example"},
                                             client, search_provider=SearchProvider(), profile_id="fixture")
        self.assertEqual(result["provider"], "rss")
        self.assertEqual(client.requests, [selected_url, origin + "/careers", origin + "/careers/jobs.xml"])
        with store.engine.begin() as connection:
            store._audit(connection, "fixture", "COMPANY_DISCOVERED", {
                "company_id": company["company_id"],
            })
            # A pre-feature source receipt remains unattributed when the field is absent.
            store._audit(connection, company["company_id"], "COMPANY_SOURCE_DISCOVERED", {
                "company_source_id": result["company_source_id"], "legacy": True,
            })
        store.engine.dispose()
        reopened = Store(personal_url)
        self.addCleanup(lambda: reopened.engine.dispose())
        reopened.bind_workspace_mode("PERSONAL")
        with TestClient(create_app(reopened, origin, self.root,
                                   "redis://127.0.0.1:1/0", operation_mode="PERSONAL")) as api:
            response = api.get("/company-sources/view", params={"profile_id": "fixture"})
            other_profile = api.get("/company-sources/view", params={"profile_id": "unassociated-profile"})
        self.assertEqual(response.status_code, 200)
        source_view = next(row for row in response.json()["company_sources"]
                           if row["id"] == result["company_source_id"])
        details = source_view["provenance"]["events"]
        source_event = next(item for item in details if item["action"] == "COMPANY_SOURCE_DISCOVERED"
                            and item["details"].get("company_source_id") == result["company_source_id"]
                            and item["details"].get("jobs_imported") is not None)
        self.assertEqual(source_event["details"]["web_search_origin"], {
            "kind": "WEB_SEARCH", "site": origin,
        })
        legacy_event = next(item for item in details if item["action"] == "COMPANY_SOURCE_DISCOVERED"
                            and "jobs_imported" not in item["details"])
        self.assertNotIn("web_search_origin", legacy_event["details"])
        serialized = str(details)
        for excluded in ("untrusted-provider-label", "private title", "private snippet",
                         "search-secret", "#ignored", selected_url):
            self.assertNotIn(excluded, serialized)
        other_source = next(row for row in other_profile.json()["company_sources"]
                            if row["id"] == result["company_source_id"])
        self.assertFalse(other_source["profile_company_associated"])
        self.assertNotIn("web_search_origin", str(other_source["provenance"]["events"]))

    def test_mismatched_search_response_never_creates_source_origin(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        requested = "https://employer.example/company"

        class SearchProvider:
            provider_id = "synthetic-search"

            def search(self, query, *, limit):
                return [{"url": requested, "title": "Employer careers"}]

        class MismatchedTransport:
            bounded_redirects = True
            fixture_only = True

            def allowed(self, url):
                return True

            def get(self, url):
                return SimpleNamespace(url="https://other.example/company", text="Employer Example careers")

        with self.assertRaisesRegex(ValueError, "COMPANY_OFFICIAL_WEBSITE_NOT_FOUND"):
            discover_company_source(self.store, {"company_name": "Employer Example"},
                                    MismatchedTransport(), search_provider=SearchProvider())
        with self.store.engine.connect() as connection:
            events = [dict(row) for row in connection.execute(select(m.audit)).mappings().all()]
        self.assertTrue(any(row["action"] == "COMPANY_SEARCH_REVIEW" for row in events))
        self.assertFalse(any(row["action"] == "COMPANY_SOURCE_DISCOVERED"
                             and row["payload"].get("web_search_origin") for row in events))

    def test_search_site_origin_survives_normal_greenhouse_enrollment(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        selected_url = "https://employer.example/home?private-query=1"
        origin = "https://employer.example"
        pages = {
            selected_url: SimpleNamespace(url=selected_url, text=
                '<h1>Employer Example</h1><a href="/careers">Careers</a>'),
            origin + "/careers": SimpleNamespace(url=origin + "/careers", text=
                '<h1>Employer Example Careers</h1><script src="https://boards.greenhouse.io/embed/job_board/js?for=employer"></script>'),
        }

        class SearchProvider:
            provider_id = "private-provider-label"

            def search(self, query, *, limit):
                return [{"url": selected_url, "title": "private ATS title", "snippet": "private ATS snippet"}]

        class MockPublicTransport:
            bounded_redirects = True
            fixture_only = False

            def __init__(self):
                self.requests = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                parsed = urlsplit(url)
                return parsed.scheme == "https" and parsed.hostname in {
                    "employer.example", "boards.greenhouse.io",
                }

            def get(self, url):
                self.requests.append(url)
                return pages[url]

        client = MockPublicTransport()
        store, personal_url = self._personal_origin_store()
        company_id = identity("public-company-origin", origin)
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": company_id, "name": "Canonical Provider Holdings", "domain": "",
            })
        from services.company_discovery.domains import record_company_domain
        record_company_domain(store, company_id, origin, "VERIFIED_EXISTING_DOMAIN",
                              ["synthetic independently verified employer domain"])
        synthetic_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("services.company_discovery.fetch_policy.socket.getaddrinfo", return_value=synthetic_dns), \
                patch("services.discovery.sources.collect.collect_source", return_value={"jobs_seen": 0}) as collect:
            result = discover_company_source(store, {"company_name": "Employer Example"},
                                             client, search_provider=SearchProvider(), profile_id="fixture")
        self.assertEqual(result["provider"], "greenhouse")
        self.assertEqual(result["tenant"], "employer")
        self.assertEqual(result["endpoint"],
                         "https://boards-api.greenhouse.io/v1/boards/employer/jobs")
        self.assertEqual(result["jobs_enumerated"], 0)
        self.assertEqual(result["jobs_imported"], 0)
        collect.assert_called_once()
        self.assertEqual(client.requests, [selected_url, origin + "/careers"])
        from services.company_discovery.ats_enrollment import bound_company_source
        with store.engine.begin() as connection:
            persisted_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == result["company_source_id"])).mappings().one())
            collector = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == persisted_source["collector_source_id"])).mappings().one())
            bound = bound_company_source(store, connection, collector, lock=True)
        self.assertEqual(persisted_source["company_id"], company_id)
        self.assertEqual(persisted_source["provider"], "greenhouse")
        self.assertEqual(persisted_source["tenant"], "employer")
        self.assertEqual(persisted_source["endpoint"], result["endpoint"])
        self.assertEqual(persisted_source["collection_strategy"], "API")
        self.assertTrue(persisted_source["enabled"])
        self.assertTrue(persisted_source["discovered_automatically"])
        self.assertEqual(collector["id"], persisted_source["collector_source_id"])
        self.assertEqual(bound["id"], persisted_source["id"])
        with store.engine.begin() as connection:
            store._audit(connection, "fixture", "COMPANY_DISCOVERED", {
                "company_id": company_id,
            })
        store.engine.dispose()
        reopened = Store(personal_url)
        self.addCleanup(lambda: reopened.engine.dispose())
        reopened.bind_workspace_mode("PERSONAL")
        with TestClient(create_app(reopened, origin, self.root,
                                   "redis://127.0.0.1:1/0", operation_mode="PERSONAL")) as api:
            response = api.get("/company-sources/view", params={"profile_id": "fixture"})
            other_profile = api.get("/company-sources/view", params={"profile_id": "unassociated-profile"})
        self.assertEqual(response.status_code, 200)
        source = next(row for row in response.json()["company_sources"]
                      if row["id"] == result["company_source_id"])
        event = next(item for item in source["provenance"]["events"]
                     if item["action"] == "COMPANY_SOURCE_DISCOVERED")
        self.assertEqual(event["details"]["web_search_origin"], {
            "kind": "WEB_SEARCH", "site": origin,
        })
        serialized = str(response.json())
        for excluded in ("private-provider-label", "private-query", "private ATS title",
                         "private ATS snippet", selected_url):
            self.assertNotIn(excluded, serialized)
        other_source = next(row for row in other_profile.json()["company_sources"]
                            if row["id"] == result["company_source_id"])
        self.assertFalse(other_source["profile_company_associated"])
        self.assertNotIn("web_search_origin", str(other_source["provenance"]["events"]))

    def test_custom_domain_ats_detection_is_audited_without_claiming_application_support(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(
                url=origin + "/",
                text='<h1>Employer Example</h1><header><a href="/careers">Careers</a></header>',
            ),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<script src="https://boards.greenhouse.io/embed/job_board/js?for=employer"></script>'
                     '<link rel="alternate" type="application/rss+xml" href="/careers/jobs.xml">',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                return pages[url]

        class SearchProvider:
            provider_id = "fixture-search"

            def search(self, query, *, limit):
                return [{"url": origin + "/", "title": "Employer Careers", "snippet": "Open roles"}]

        with self.assertRaisesRegex(ValueError, "COMPANY_ATS_ENUMERATION_UNSUPPORTED"):
            discover_company_source(self.store, {"company_name": "Employer Example"},
                                    FixtureTransport(), search_provider=SearchProvider())
        with self.store.engine.connect() as connection:
            events = [dict(row) for row in connection.execute(select(m.audit)).mappings().all()]
        event = next(row for row in events if row["action"] == "COMPANY_ATS_DETECTION_REVIEW")
        self.assertEqual(event["payload"]["provider"], "greenhouse")
        self.assertEqual(event["payload"]["visible_careers_url"], origin + "/careers")
        self.assertFalse(event["payload"]["application_supported"])
        self.assertEqual(event["payload"]["discovery_method"], "WEB_SEARCH")
        self.assertEqual(event["payload"]["search_provider"], "fixture-search")
        self.assertEqual(event["payload"]["search_query"], "Employer Example careers jobs")

    def test_adp_detection_requires_explicit_same_origin_feed_and_never_claims_application_support(self):
        from types import SimpleNamespace
        import json
        from services.company_discovery.flywheel import discover_company_source

        clients = {}

        def run_discovery(origin, company_name, careers_markup):
            feed_url = origin + "/jobs.json"
            pages = {
                origin + "/": SimpleNamespace(
                    url=origin + "/", text='<h1>' + company_name + '</h1><a href="/careers">Careers</a>',
                    headers={"content-type": "text/html"}, history=(), content=b"",
                ),
                origin + "/careers": SimpleNamespace(
                    url=origin + "/careers", text=careers_markup,
                    headers={"content-type": "text/html"}, history=(), content=b"",
                ),
                feed_url: SimpleNamespace(
                    url=feed_url,
                    text=json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [
                        {"id": "adp-job-1", "title": "Systems Analyst", "url": origin + "/jobs/1"},
                    ]}),
                    headers={"content-type": "application/feed+json"}, history=(), content=b"",
                ),
                origin + "/jobs/1": httpx.Response(
                    200, text="<h1>Systems Analyst</h1>", headers={"content-type": "text/html"},
                    request=httpx.Request("GET", origin + "/jobs/1"),
                ),
            }

            class FixtureTransport:
                bounded_redirects = True
                fixture_only = True

                def __init__(self):
                    self.urls = []

                def allowed(self, url):
                    from urllib.parse import urlsplit
                    parsed = urlsplit(url)
                    return parsed.scheme == "https" and parsed.netloc == urlsplit(origin).netloc

                def get(self, url):
                    self.urls.append(url)
                    if url not in pages:
                        raise AssertionError("unexpected fixture fetch: " + url)
                    return pages[url]

            client = FixtureTransport()
            clients[company_name] = client
            result = discover_company_source(self.store, {
                "company_name": company_name, "company_website": origin + "/",
            }, client)
            return result, client

        adp_script = '<script src="https://jobs.adp.com/careers/detail/123"></script>'
        unlabelled_origin = "https://gate-employer.example"
        try:
            run_discovery(
                unlabelled_origin, "Gate Employer",
                adp_script + '<link rel="alternate" type="application/feed+json" href="/updates.json">',
            )
        except ValueError as error:
            self.assertEqual(str(error), "COMPANY_ATS_ENUMERATION_UNSUPPORTED")
        else:
            self.fail("ADP detection must not authorize an unlabeled public feed")

        with self.store.engine.connect() as connection:
            unlabelled_company = resolve_company(self.store, {
                "company_name": "Gate Employer", "company_website": unlabelled_origin + "/",
            })["company_id"]
            self.assertIsNone(connection.execute(select(m.companies.c.id).where(
                m.companies.c.id == unlabelled_company
            )).scalar_one_or_none())
            unlabelled_ats_event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == unlabelled_company,
                m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
            )).mappings().one()
            rejected_sources = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == unlabelled_company
            )).mappings().all()
        self.assertEqual(unlabelled_ats_event["payload"]["status"], "MATCH")
        self.assertEqual(unlabelled_ats_event["payload"]["visible_careers_url"], unlabelled_origin + "/careers")
        self.assertEqual(unlabelled_ats_event["payload"]["provider"], "adp_recruiting")
        self.assertIn("SCRIPT_URL", unlabelled_ats_event["payload"]["evidence"])
        self.assertFalse(unlabelled_ats_event["payload"]["application_supported"])
        self.assertEqual(rejected_sources, [])
        unlabelled_client = clients["Gate Employer"]
        self.assertTrue(all(unlabelled_client.allowed(url) for url in unlabelled_client.urls))
        self.assertNotIn(unlabelled_origin + "/updates.json", unlabelled_client.urls)

        accepted_origin = "https://feed-employer.example"
        accepted, accepted_client = run_discovery(
            accepted_origin, "Feed Employer",
            adp_script + '<link rel="alternate" type="application/feed+json" title="Jobs" href="/jobs.json">',
        )
        self.assertEqual(accepted["provider"], "json_feed")
        self.assertEqual(accepted["endpoint"], accepted_origin + "/jobs.json")
        self.assertEqual(accepted["jobs_enumerated"], 1)
        self.assertTrue(all(accepted_client.allowed(url) for url in accepted_client.urls))
        self.assertEqual(accepted_client.urls.count(accepted_origin + "/jobs.json"), 1)
        with self.store.engine.connect() as connection:
            accepted_ats_event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == accepted["company"]["company_id"],
                m.audit.c.action == "COMPANY_ATS_DETECTION_REVIEW",
            )).mappings().one()
            source_event = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == accepted["company"]["company_id"],
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).mappings().one()
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == accepted["company_source_id"]
            )).mappings().one()
        self.assertEqual(accepted_ats_event["payload"]["status"], "MATCH")
        self.assertEqual(accepted_ats_event["payload"]["provider"], "adp_recruiting")
        self.assertIn("SCRIPT_URL", accepted_ats_event["payload"]["evidence"])
        self.assertFalse(accepted_ats_event["payload"]["application_supported"])
        self.assertEqual(source_event["payload"]["collection_strategy"], "PUBLIC_JSON")
        self.assertEqual(source["provider"], "json_feed")
        self.assertEqual(source["collection_strategy"], "PUBLIC_JSON")

    def test_rss_precedes_job_titled_generic_json_parse_failure(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://fallback-employer.example"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text=
                '<h1>Fallback Employer</h1><a href="/careers">Careers</a>'),
            origin + "/careers": SimpleNamespace(url=origin + "/careers", text=
                '<link rel="alternate" type="application/json" title="Jobs" href="/jobs.json">'
                '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'),
            origin + "/jobs.json": SimpleNamespace(url=origin + "/jobs.json", text=
                '{"version":"https://jsonfeed.org/version/1.1","items":"not-a-list"}'),
            origin + "/jobs.xml": SimpleNamespace(url=origin + "/jobs.xml", text=
                "<rss><channel></channel></rss>"),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                parsed = urlsplit(url)
                return parsed.scheme == "https" and parsed.netloc == "fallback-employer.example"

            def get(self, url):
                self.urls.append(url)
                return pages[url]

        client = FixtureTransport()
        result = discover_company_source(self.store, {
            "company_name": "Fallback Employer", "company_website": origin + "/",
        }, client)
        self.assertEqual(result["provider"], "rss")
        self.assertEqual(result["endpoint"], origin + "/jobs.xml")
        self.assertEqual(result["jobs_enumerated"], 0)
        self.assertEqual(result["feed_errors"], [{
            "feed_index": 2, "strategy": "PUBLIC_JSON", "error_code": "SOURCE_UNAVAILABLE",
        }])
        self.assertEqual(client.urls, [
            origin + "/", origin + "/careers", origin + "/jobs.xml", origin + "/jobs.json",
        ])
        with self.store.engine.connect() as connection:
            source = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == result["company_source_id"]
            )).mappings().one()
        self.assertEqual(source["provider"], "rss")
        self.assertEqual(source["collection_strategy"], "RSS")
        self.assertEqual(source["endpoint"], origin + "/jobs.xml")

    def test_custom_domain_ats_signature_corroborates_a_guessed_career_route(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text="<h1>Employer</h1>"),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<script src="https://boards.greenhouse.io/embed/job_board/js?for=employer"></script>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                if url not in pages:
                    from types import SimpleNamespace
                    error = httpx.HTTPStatusError(
                        "not found", request=httpx.Request("GET", url),
                        response=httpx.Response(404, request=httpx.Request("GET", url)),
                    )
                    raise error
                return pages[url]

        with self.assertRaisesRegex(ValueError, "COMPANY_ATS_ENUMERATION_UNSUPPORTED"):
            discover_company_source(self.store, {
                "company_name": "Employer Example", "company_website": origin + "/",
            }, FixtureTransport())
        with self.store.engine.connect() as connection:
            events = [dict(row) for row in connection.execute(select(m.audit)).mappings().all()]
        event = next(row for row in events if row["action"] == "COMPANY_ATS_DETECTION_REVIEW")
        self.assertEqual(event["payload"]["provider"], "greenhouse")
        self.assertEqual(event["payload"]["visible_careers_url"], origin + "/careers")

    def test_company_discovery_blocks_private_or_off_origin_fetch_targets(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text='<nav><a href="/careers">Careers</a></nav>'),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<main><a data-provider="mock-ats" data-tenant="employer" href="http://169.254.169.254/latest/meta-data">Open roles</a></main>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                parts = urlsplit(url)
                return (parts.scheme, parts.netloc) == ("https", "employer.example")

            def get(self, url):
                self.urls.append(url)
                return pages[url]

        client = FixtureTransport()
        with self.assertRaisesRegex(ValueError, "COMPANY_DISCOVERY_URL_BLOCKED"):
            discover_company_source(self.store, {
                "company_name": "Employer Example", "company_website": origin + "/",
            }, client)
        self.assertNotIn("http://169.254.169.254/latest/meta-data", client.urls)

    def test_company_discovery_rejects_cross_origin_redirect_result(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        class RedirectingTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                self.urls.append(url)
                return SimpleNamespace(url="http://169.254.169.254/metadata", text="")

        client = RedirectingTransport()
        with self.assertRaisesRegex(ValueError, "COMPANY_DISCOVERY_REDIRECT_BLOCKED"):
            discover_company_source(self.store, {
                "company_name": "Employer Example", "company_website": "https://employer.example/",
            }, client)
        self.assertEqual(client.urls, ["https://employer.example/"])

    def test_career_discovery_accepts_common_route_only_with_ats_content(self):
        from types import SimpleNamespace
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text="<main>Welcome to Employer</main>"),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<main><a data-provider="mock-ats" data-tenant="employer" href="/ats/jobs">Open roles</a></main>',
            ),
        }

        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                from urllib.parse import urlsplit
                return (urlsplit(url).scheme, urlsplit(url).netloc) == ("https", "employer.example")

            def get(self, url):
                self.urls.append(url)
                if url == origin + "/ats/jobs":
                    return SimpleNamespace(url=url, json=lambda: {"jobs": []})
                if url not in pages:
                    import httpx
                    request = httpx.Request("GET", url)
                    response = httpx.Response(404, request=request)
                    raise httpx.HTTPStatusError("not found", request=request, response=response)
                return pages[url]

        client = FixtureTransport()
        result = discover_company_source(self.store, {
            "company_name": "Employer Example", "company_website": origin + "/",
        }, client)
        self.assertEqual(result["careers_url"], origin + "/careers")
        self.assertIn(origin + "/careers", client.urls)
    def test_api_can_queue_user_added_company_without_performing_network_io(self):
        with fixture_server() as origin, TestClient(create_app(
            self.store, origin, self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )) as client:
            response = client.post("/companies/discovery", json={
                "company_name": "Example Systems Inc.",
                "company_website": origin + "/company",
                "reason": "USER_ADDED_COMPANY",
                "profile_id": "fixture",
            })
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["status"], "QUEUED")
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == body["operation_id"]
            )).mappings().one()
        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")

    def test_already_monitored_company_is_not_requeued_for_ordinary_trigger(self):
        with fixture_server() as origin:
            candidate = {
                "company_name": "Example Systems Inc.",
                "company_website": origin + "/company",
            }
            company_id = identity(candidate["company_website"])
            with self.store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": company_id, "name": candidate["company_name"],
                    "domain": candidate["company_website"],
                })
                upsert(connection, m.company_sources, {
                    "id": "source", "company_id": company_id,
                    "provider": "mock-ats", "tenant": "example",
                    "endpoint": origin + "/ats/example/jobs",
                    "discovered_automatically": True,
                })
            result = queue_company_discovery(
                self.store, candidate, "HIGH_MATCH_JOB", "fixture"
            )
        self.assertEqual(result["status"], "ALREADY_MONITORED")
        self.assertIsNone(result["operation_id"])


class UsefulJobDiscoveryTests(unittest.TestCase):
    """Exercise batch admission from persisted job evidence, without a collector or worker."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.url = f"sqlite:///{(Path(directory.name) / 'admission.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(lambda: self.store.engine.dispose())
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)

    def _seed_matched_job(self, company):
        from services.company_discovery.domains import record_company_domain

        stamp = "2026-12-01T00:00:00Z"
        endpoint = f"https://board.example/{company}/feed"
        url = f"https://board.example/{company}/jobs/1"
        job_id = f"job-{company}"
        profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(id=company, name=f"{company} Systems", domain=""))
            connection.execute(m.company_sources.insert().values(
                id=f"board-{company}", company_id=company, provider="rss", tenant=company,
                endpoint=endpoint, collection_strategy="RSS", discovered_automatically=True,
                last_success=stamp))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id=company, requisition="1", title="Python Engineer",
                description="Python and SQL", skills=["Python", "SQL"], location="Remote",
                remote_type="REMOTE", attributes={"source_resolution": {"selected_candidate_id": company}}))
            connection.execute(m.matches.insert().values(
                id=company, job_id=job_id, profile_id=profile["id"], profile_version=profile["version"],
                score=95, missing=[], components={}))
            connection.execute(m.postings.insert().values(
                id=company, job_id=job_id, source="board", source_job_id=job_id,
                source_url=endpoint, application_url=url, raw={}, fetched_at=stamp))
            connection.execute(m.posting_snapshots.insert().values(
                id=company, posting_id=company, raw={}, sha256=hashlib.sha256(b"{}").hexdigest(),
                retrieved_at=stamp))
            connection.execute(m.source_quality_observations.insert().values(
                id=company, company_source_id=f"board-{company}", source_endpoint=endpoint,
                observed_at=stamp, succeeded=True, available=True))
            connection.execute(m.posting_value_candidates.insert().values(
                id=company, posting_id=company, posting_snapshot_id=company,
                company_source_id=f"board-{company}", quality_observation_id=company,
                normalized={"attributes": {"source_endpoint": endpoint}},
                observed_at=stamp, application_url=url))
        record_company_domain(self.store, company, f"{company}.example",
                              "FIRST_PARTY_JOB_LINK", ["Synthetic first-party evidence"])
        return job_id

    def _reopen(self):
        self.store.engine.dispose()
        self.store = Store(self.url)

    def _admit(self, jobs, new_companies=()):
        profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            record_discovery_requests(connection, jobs, profile, new_company_ids=new_companies)

    def _only_pending_discovery(self):
        with self.store.engine.connect() as connection:
            request = connection.execute(select(m.company_discovery_requests)).mappings().one()
            operation = connection.execute(select(m.operations)).mappings().one()
            authorized = connection.execute(select(m.audit.c.entity_id).where(
                m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED")).scalar_one()
        self.assertEqual(authorized, request["id"])
        self.assertEqual(request["trigger_job_id"], "job-new")
        self.assertEqual(request["company_id"], "new")
        self.assertEqual(request["state"], "QUEUED")
        self.assertEqual(request["authorization"], "VERIFIED_DOMAIN")
        self.assertEqual(request["selected_website"], "https://new.example/")
        self.assertEqual(request["domain_evidence"][0]["domain"], "new.example")
        self.assertEqual(request["highest_match_score"], 95)
        self.assertIn("PREVIOUSLY_UNSEEN_COMPANY", request["reasons"])
        self.assertIn("HIGH_MATCH_JOB", request["reasons"])
        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["entity_id"], "new")
        self.assertEqual(operation["id"], request["operation_id"])
        self.assertEqual(operation["params"]["dispatch_priority"], "HIGH")
        self.assertEqual(operation["params"]["fetch_mode"], "PUBLIC_HTTPS")
        self.assertEqual(operation["params"]["profile_id"], request["profile_id"])
        self.assertEqual(operation["params"]["profile_version"], request["profile_version"])
        self.assertEqual(operation["params"]["discovery_request_id"], request["id"])
        self.assertEqual(operation["params"]["discovery_request_revision"], request["revision"])
        self.assertEqual(operation["params"]["candidate"]["company_website"], "https://new.example/")
        return request["id"], request["revision"], operation["id"]

    def test_mixed_batch_queues_only_unmonitored_employer_across_restart_and_replay(self):
        from services.company_discovery.monitoring import configure_monitoring, source_version
        from services.company_discovery.sources import upsert_company_job_source
        from services.discovery.search_profiles import save_search_profile

        known = self._seed_matched_job("known")
        save_search_profile(self.store, dict(
            id="all", profile_id="fixture", name="All sources", source_ids=[]))
        direct = upsert_company_job_source(
            self.store, company_id="known", provider="rss", tenant_identifier="known",
            career_url="https://known.example/careers", feed_url="https://known.example/feed",
            collection_strategy="RSS", last_success="2026-12-01T00:00:00Z")
        # Without an active monitor the same job qualifies, even without the new-company flag.
        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            record_discovery_requests(connection, [known], profile)
            self.assertEqual(connection.execute(select(m.operations.c.entity_id)).scalar_one(), "known")
            connection.rollback()
        monitor = configure_monitoring(self.store, direct["id"], source_version(direct), 0, 3600)
        self.assertTrue(monitor["enabled"])
        new = self._seed_matched_job("new")
        self._admit([known, new], {"new"})
        first = self._only_pending_discovery()
        self._reopen()
        self.assertEqual(self._only_pending_discovery(), first)
        self._admit([new, known])
        self._reopen()
        self.assertEqual(self._only_pending_discovery(), first)

    def test_failed_enqueue_rolls_back_and_readmission_queues_once(self):
        job = self._seed_matched_job("new")
        with patch("services.company_discovery.requests.enqueue_operation",
                   side_effect=RuntimeError("synthetic enqueue failure")) as enqueue:
            with self.assertRaisesRegex(RuntimeError, "synthetic enqueue failure"):
                self._admit([job], {"new"})
            enqueue.assert_called_once()
        self._reopen()
        self.assertEqual(self.store.count("company_discovery_requests"), 0)
        self.assertEqual(self.store.count("worker_operations"), 0)
        self._admit([job], {"new"})
        self._reopen()
        self._only_pending_discovery()


if __name__ == "__main__":
    unittest.main()
