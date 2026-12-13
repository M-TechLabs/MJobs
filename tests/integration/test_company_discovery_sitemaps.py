"""Synthetic end-to-end coverage for sitemap-backed company career discovery."""
from pathlib import Path
import json
import tempfile
import unittest
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

import httpx

from packages.persistence.store import Store


class SitemapCompanyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'sitemap.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self._personal_store_count = 0

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _client(self, origin, pages):
        class FixtureTransport:
            bounded_redirects = True
            fixture_only = True

            def __init__(self):
                self.urls = []

            def allowed(self, url):
                parts = urlsplit(url)
                return (parts.scheme, parts.netloc) == ("https", urlsplit(origin).netloc)

            def get(self, url):
                self.urls.append(url)
                if url not in pages:
                    request = httpx.Request("GET", url)
                    response = httpx.Response(404, request=request)
                    raise httpx.HTTPStatusError("not found", request=request, response=response)
                return pages[url]

        return FixtureTransport()

    def _verified_public_store(self, origin):
        from packages.persistence import models as m
        from packages.persistence.store import upsert
        from services.company_discovery.domains import record_company_domain
        from services.company_discovery.public_resolution import resolve_public_company

        # Public-flow fixtures need their own fresh database: workspace mode is
        # immutable after setUp has bound the existing fixture database.
        self.store.engine.dispose()
        self._personal_store_count += 1
        database = Path(self.temp.name) / f"personal-{self._personal_store_count}.db"
        self.store = Store(f"sqlite:///{database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        candidate = {
            "company_name": "Employer Example",
            "company_website": origin + "/",
        }
        resolved = resolve_public_company(self.store, candidate)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": resolved["company_id"], "name": "Employer Example", "domain": "",
            })
        record_company_domain(
            self.store, resolved["company_id"], origin,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic independently verified employer domain"],
        )
        return candidate

    def _public_fixture_client(self, origin, pages):
        """Use the public-client flow with only its request boundary replaced by fixtures."""
        from services.company_discovery.public_client import PublicCompanyClient

        class LocalPublicClient(PublicCompanyClient):
            def __init__(self):
                super().__init__(origin)
                self.urls = []

            def _request_once(self, url, _deadline):
                self.urls.append(url)
                path = urlsplit(url).path
                entry = pages.get(path)
                if entry is None:
                    status, body, media_type = 404, "", "text/html"
                else:
                    status, body, media_type = entry
                request = httpx.Request("GET", url)
                return httpx.Response(
                    status, content=body.encode("utf-8"),
                    headers={"content-type": media_type}, request=request,
                )

        return LocalPublicClient()

    @staticmethod
    def _json_feed_page():
        return json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": []})

    def test_homepage_structured_url_hint_is_separately_corroborated_before_enrollment(self):
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        career_path = "/work-with-us"
        homepage = (
            '<html><script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@type": "Organization",
                          "name": "Employer Example", "url": origin + career_path})
            + "</script></html>"
        )
        career_page = (
            '<html><head><title>Careers</title>'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "</head><body><h1>Open roles</h1></body></html>"
        )
        pages = {
            "/robots.txt": (200, "User-agent: *\nAllow: /", "text/plain"),
            "/": (200, homepage, "text/html"),
            career_path: (200, career_page, "text/html"),
            "/jobs.json": (200, self._json_feed_page(), "application/feed+json"),
        }
        candidate = self._verified_public_store(origin)
        client = self._public_fixture_client(origin, pages)
        try:
            with patch("services.company_discovery.flywheel.common_career_routes",
                       side_effect=AssertionError("explicit structured URL should precede guesses")):
                result = discover_company_source(self.store, candidate, client)
            self.assertEqual(result["careers_url"], origin + career_path)
            self.assertEqual(client.urls, [
                origin + "/robots.txt", origin + "/", origin + career_path,
                origin + "/jobs.json",
            ])
            self.assertEqual(self.store.count("company_job_sources"), 1)
        finally:
            client.close()

    def test_hyphenated_sitemap_location_precedes_common_route_guesses(self):
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        sitemap = (
            '<html><head><link rel="sitemap" type="application/xml" '
            'href="/sitemap.xml"></head><body>Employer Example</body></html>'
        )
        sitemap_xml = (
            "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">"
            f"<url><loc>{origin}/join-us</loc></url></urlset>"
        )
        career_page = (
            '<html><head><title>Careers</title>'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "</head><body><h1>Open roles</h1></body></html>"
        )
        pages = {
            "/robots.txt": (200, "User-agent: *\nAllow: /", "text/plain"),
            "/": (200, sitemap, "text/html"),
            "/sitemap.xml": (200, sitemap_xml, "application/xml"),
            "/join-us": (200, career_page, "text/html"),
            "/jobs.json": (200, self._json_feed_page(), "application/feed+json"),
        }
        candidate = self._verified_public_store(origin)
        client = self._public_fixture_client(origin, pages)
        try:
            with patch("services.company_discovery.flywheel.common_career_routes",
                       side_effect=AssertionError("explicit sitemap URL should precede guesses")):
                result = discover_company_source(self.store, candidate, client)
            self.assertEqual(result["careers_url"], origin + "/join-us")
            self.assertEqual(client.urls, [
                origin + "/robots.txt", origin + "/", origin + "/sitemap.xml",
                origin + "/join-us", origin + "/jobs.json",
            ])
            self.assertEqual(self.store.count("company_job_sources"), 1)
        finally:
            client.close()

    def test_off_origin_structured_hint_and_unconfirmed_same_origin_page_do_not_enroll(self):
        from services.company_discovery.flywheel import discover_company_source
        from services.company_discovery.public_client import PublicFetchError

        origin = "https://employer.example"
        off_origin_homepage = (
            '<html><script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@type": "Organization",
                          "name": "Employer Example", "url": "https://outside.example/careers"})
            + "</script></html>"
        )
        unrelated_career_target = "<html><title>About us</title><p>Company information.</p></html>"
        for homepage, pages, expected_urls in (
            (off_origin_homepage, {
                "/robots.txt": (200, "User-agent: *\nAllow: /", "text/plain"),
                "/": (200, off_origin_homepage, "text/html"),
                "/sitemap.xml": (404, "", "text/html"),
            }, [origin + "/robots.txt", origin + "/", origin + "/sitemap.xml"]),
            ('<html><script type="application/ld+json">'
             + json.dumps({"@context": "https://schema.org", "@type": "Organization",
                           "name": "Employer Example", "url": origin + "/work-with-us"})
             + "</script></html>", {
                "/robots.txt": (200, "User-agent: *\nAllow: /", "text/plain"),
                "/sitemap.xml": (404, "", "text/html"),
                "/work-with-us": (200, unrelated_career_target, "text/html"),
            }, [origin + "/robots.txt", origin + "/", origin + "/work-with-us",
                origin + "/sitemap.xml"]),
        ):
            candidate = self._verified_public_store(origin)
            client = self._public_fixture_client(origin, {**pages, "/": (200, homepage, "text/html")})
            try:
                with patch("services.company_discovery.flywheel.common_career_routes", return_value=[]):
                    with self.assertRaises(PublicFetchError) as raised:
                        discover_company_source(self.store, candidate, client)
                self.assertEqual(raised.exception.code, "COMPANY_ATS_REVIEW_REQUIRED")
                self.assertEqual(client.urls, expected_urls)
                self.assertEqual(self.store.count("company_job_sources"), 0)
                self.assertTrue(all(url.startswith(origin) for url in client.urls))
            finally:
                client.close()

    def test_sitemap_career_page_is_fetched_and_corroborated(self):
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        sitemap = origin + "/sitemap.xml"
        careers_sitemap = origin + "/sitemaps/careers.xml"
        careers = origin + "/careers"
        pages = {
            origin + "/": SimpleNamespace(
                url=origin + "/",
                text='<link rel="sitemap" type="application/xml" href="/sitemap.xml">',
            ),
            sitemap: SimpleNamespace(url=sitemap, text="<sitemapindex />"),
            careers_sitemap: SimpleNamespace(url=careers_sitemap, text="<urlset />"),
            careers: SimpleNamespace(
                url=careers,
                text='<a data-provider="mock-ats" data-tenant="employer" href="/ats/jobs">Open roles</a>',
            ),
            origin + "/ats/jobs": SimpleNamespace(url=origin + "/ats/jobs", json=lambda: {"jobs": []}),
        }
        client = self._client(origin, pages)

        # The XML parser contract is owned by the parallel career_pages slice.
        with patch("services.company_discovery.flywheel.sitemap_locations", create=True,
                   return_value=[sitemap]), patch(
            "services.company_discovery.flywheel.parse_sitemap", create=True,
            side_effect=[
                {"career_pages": [], "child_sitemaps": [careers_sitemap]},
                {"career_pages": [careers], "child_sitemaps": []},
            ],
        ):
            result = discover_company_source(self.store, {
                "company_name": "Employer Example", "company_website": origin + "/",
            }, client)

        self.assertEqual(result["careers_url"], careers)
        self.assertEqual(result["provider"], "mock-ats")
        self.assertIn(sitemap, client.urls)
        self.assertIn(careers_sitemap, client.urls)
        self.assertIn(careers, client.urls)

    def test_existing_common_route_fallback_runs_when_sitemap_has_no_career_page(self):
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        sitemap = origin + "/sitemap.xml"
        careers = origin + "/careers"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text="<main>Employer Example</main>"),
            sitemap: SimpleNamespace(url=sitemap, text="<urlset />"),
            careers: SimpleNamespace(
                url=careers,
                text='<a data-provider="mock-ats" data-tenant="employer" href="/ats/jobs">Open roles</a>',
            ),
            origin + "/ats/jobs": SimpleNamespace(url=origin + "/ats/jobs", json=lambda: {"jobs": []}),
        }
        client = self._client(origin, pages)

        with patch("services.company_discovery.flywheel.sitemap_locations", create=True,
                   return_value=[sitemap]), patch(
            "services.company_discovery.flywheel.parse_sitemap", create=True,
            return_value={"career_pages": [], "child_sitemaps": []},
        ):
            result = discover_company_source(self.store, {
                "company_name": "Employer Example", "company_website": origin + "/",
            }, client)

        self.assertEqual(result["careers_url"], careers)
        self.assertIn(careers, client.urls)

    def test_external_sitemap_locations_never_receive_a_request(self):
        from services.company_discovery.flywheel import discover_company_source

        origin = "https://employer.example"
        sitemap = origin + "/sitemap.xml"
        pages = {
            origin + "/": SimpleNamespace(url=origin + "/", text="<main>Employer Example</main>"),
            sitemap: SimpleNamespace(url=sitemap, text="<urlset />"),
        }
        client = self._client(origin, pages)

        with patch("services.company_discovery.flywheel.sitemap_locations", create=True,
                   return_value=[sitemap]), patch(
            "services.company_discovery.flywheel.parse_sitemap", create=True,
            return_value={"career_pages": ["https://outside.example/careers"], "child_sitemaps": []},
        ):
            with self.assertRaisesRegex(ValueError, "COMPANY_ATS_REVIEW_REQUIRED"):
                discover_company_source(self.store, {
                    "company_name": "Employer Example", "company_website": origin + "/",
                }, client)

        self.assertEqual(client.urls, [origin + "/", sitemap, origin + "/careers",
                                       origin + "/jobs", origin + "/careers/jobs",
                                       origin + "/jobs/search", origin + "/work-with-us",
                                       origin + "/join-us", origin + "/join-our-team",
                                       origin + "/employment", origin + "/opportunities"])
        self.assertFalse(any(urlsplit(url).netloc != urlsplit(origin).netloc for url in client.urls))
        self.assertEqual(self.store.count("company_job_sources"), 0)


if __name__ == "__main__":
    unittest.main()
