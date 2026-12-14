"""MJ-REQ-064 controlled flywheel regressions for advisory ATS evidence.

Only synthetic in-memory fixtures are used. No serial ATS or provider traffic,
credentials, probing, browser fixture or enrollment side effect is performed.
"""
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from tests.integration.test_spine import PROFILE


class _FixtureTransport:
    """Bounded synthetic public transport; only the declared pages are fetched."""

    bounded_redirects = True
    fixture_only = True

    def __init__(self, pages):
        self.pages = pages
        self.urls = []

    def allowed(self, url):
        return url in self.pages

    def get(self, url):
        self.urls.append(url)
        return self.pages[url]


class AtsDetectionFlywheelSignals064Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_tenantless_greenhouse_hint_does_not_suppress_same_origin_feed(self):
        origin = "https://employer.example"
        feed_url = origin + "/jobs.xml"
        pages = {
            origin + "/": SimpleNamespace(
                url=origin + "/",
                text='<h1>Employer Example</h1><a href="/careers">Careers</a>',
                headers={"content-type": "text/html"}, history=(), content=b"",
            ),
            origin + "/careers": SimpleNamespace(
                url=origin + "/careers",
                text='<link rel="preconnect" href="https://boards.greenhouse.io">'
                     '<link rel="alternate" type="application/rss+xml" '
                     'title="Jobs" href="/jobs.xml">',
                headers={"content-type": "text/html"}, history=(), content=b"",
            ),
            feed_url: SimpleNamespace(
                url=feed_url,
                text='<?xml version="1.0"?><rss version="2.0"><channel>'
                     '<item><title>Systems Analyst</title>'
                     f'<link>{origin}/jobs/1</link></item></channel></rss>',
                headers={"content-type": "application/rss+xml"},
                history=(), content=b"",
            ),
        }
        client = _FixtureTransport(pages)

        result = discover_company_source(self.store, {
            "company_name": "Employer Example", "company_website": origin + "/",
        }, client)

        self.assertEqual(result["provider"], "rss")
        self.assertEqual(result["endpoint"], feed_url)
        self.assertEqual(result["careers_url"], origin + "/careers")
        self.assertEqual(client.urls, [origin + "/", origin + "/careers", feed_url])
        with self.store.engine.connect() as connection:
            sources = [dict(row) for row in connection.execute(
                select(m.company_sources)).mappings().all()]
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["provider"], "rss")
        self.assertEqual(sources[0]["company_id"], result["company"]["company_id"])
        self.assertEqual(sources[0]["endpoint"], feed_url)

    def test_verified_exact_tenant_native_route_retains_preference(self):
        origin = "https://employer.example"
        career_url = origin + "/careers"
        page = SimpleNamespace(
            url=career_url,
            text='<link rel="preconnect" href="https://jobs.lever.co">',
            headers={"content-type": "text/html"}, history=(), content=b"",
        )
        bound = {
            "source_id": "s1", "collector_source_id": "c1", "candidate_id": "cand1",
            "snapshot_id": "snap1", "snapshot_sha256": "a" * 64,
            "quality_observation_id": "q1", "provider": "greenhouse",
            "tenant": "acme", "native_job_id": "123", "title": "Engineer",
            "request_id": "req1", "company_id": "co1", "profile_id": "fixture",
            "profile_version": 1, "employer_url": career_url,
        }
        verified = {"authorization": "ATS_JOB_LINK_VERIFIED", "request_id": "req1",
                    "company_id": "co1", "native_job_link": bound}
        calls = {"count": 0}

        def check():
            calls["count"] += 1
            if calls["count"] == 1:
                return {"authorization": "ATS_JOB_LINK_CANDIDATE",
                        "native_job_link": bound}
            return verified

        resolved = {"company_id": "co1", "name": "Employer Example",
                    "domain": "employer.example", "confidence": 0.99,
                    "evidence": ["VERIFIED_DOMAIN_MATCH"]}
        guard = lambda connection: verified
        enrollment = {"provider": "greenhouse", "tenant": "acme"}

        class _NativeTransport(_FixtureTransport):
            fixture_only = False

        client = _NativeTransport({career_url: page})
        with patch("services.company_discovery.domain_acquisition."
                   "acquire_official_domain_with_native_proof",
                   return_value=(page, bound)), \
                patch("services.company_discovery.flywheel.resolve_public_company",
                      return_value=resolved), \
                patch("services.company_discovery.ats_enrollment.enroll_public_ats",
                      return_value=enrollment) as enroll:
            result = discover_company_source(
                self.store,
                {"company_name": "Employer Example", "company_website": origin + "/"},
                client, check=check, profile_id="fixture", enrollment_guard=guard)

        self.assertEqual(result, enrollment)
        enroll.assert_called_once()
        kwargs = enroll.call_args.kwargs
        self.assertEqual(kwargs["provider"], "greenhouse")
        self.assertEqual(kwargs["native_apply_proof"], bound)
        self.assertEqual(kwargs["enrollment_guard"], guard)
        self.assertEqual(kwargs["profile_id"], "fixture")
        self.assertEqual(enroll.call_args.args[2]["company_id"], "co1")
        with self.store.engine.connect() as connection:
            sources = connection.execute(select(m.company_sources)).mappings().all()
        self.assertEqual(list(sources), [])


if __name__ == "__main__":
    unittest.main()
