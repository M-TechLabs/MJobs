import unittest
from unittest.mock import patch

import httpx

from services.company_discovery.public_client import PublicFetchError
from services.dedupe.route_redirects import (
    RouteRedirectProbeClient,
    _ats_tenant_for_url,
    resolve_aggregator_redirect,
)


VERIFIED_TENANTS = [{
    "provider": "greenhouse",
    "tenant_identifier": "acme",
    "organization_identifier": "acme-org",
    "board_identifier": "acme-board",
    "confidence": 0.94,
    "evidence": ["PUBLIC_API_BOARD"],
}]


class DirectEmployerRouteRedirectTests(unittest.TestCase):
    def test_path_tenant_must_be_first_segment_not_other_metadata(self):
        for provider, host in (
            ("ashby", "jobs.ashbyhq.com"), ("workable", "apply.workable.com"),
            ("smartrecruiters", "jobs.smartrecruiters.com"),
            ("jobvite", "jobs.jobvite.com"),
        ):
            with self.subTest(provider=provider, host=host):
                client = RouteRedirectProbeClient("https://board.example/jobs/42",
                    verified_domains=[], ats_tenants=[dict(VERIFIED_TENANTS[0],
                        provider=provider, organization_identifier="other", board_identifier="42")])
                try:
                    self.assertTrue(client.allowed(f"https://{host}/acme"))
                    self.assertTrue(client.allowed(f"https://{host}/acme/job-42"))
                    for path in ("/other/acme", "/other/42", "/other/jobs/acme",
                                 "/acme/../other/job-42", "/acme/%2e%2e/other/job-42",
                                 "/acme/%252e%252e/other/job-42", "/acme%2fother/job-42",
                                 "//acme/job-42", "/acme/%5c../other"):
                        self.assertFalse(client.allowed(f"https://{host}{path}"), path)
                finally:
                    client.close()

    def test_workday_tenant_is_the_employer_host_label(self):
        client = RouteRedirectProbeClient("https://board.example/jobs/42",
            verified_domains=[], ats_tenants=[dict(VERIFIED_TENANTS[0],
                provider="workday", organization_identifier="wd5", board_identifier="External")])
        try:
            for host in ("acme.myworkdayjobs.com", "acme.wd5.myworkdayjobs.com"):
                self.assertTrue(client.allowed(f"https://{host}/en-US/External/job/42"))
            for host, path in (
                ("other.myworkdayjobs.com", "/en-US/acme/job/42"),
                ("other.wd5.myworkdayjobs.com", "/External/job/acme"),
                ("other.acme.myworkdayjobs.com", "/External/job/42"),
                ("acme.other.myworkdayjobs.com", "/External/job/42"),
                ("myworkdayjobs.com", "/acme/External/job/42"),
            ):
                self.assertFalse(client.allowed(f"https://{host}{path}"), host + path)
        finally:
            client.close()

    def test_workday_tenant_host_parsing_is_bounded_and_strict(self):
        tenant = dict(VERIFIED_TENANTS[0], provider="workday",
                      organization_identifier="", board_identifier="")
        client = RouteRedirectProbeClient(
            "https://board.example/jobs/42", verified_domains=[],
            ats_tenants=[tenant],
        )
        try:
            self.assertTrue(client.allowed(
                "https://acme.wd5.myworkdayjobs.com/External/job/42"))
            for host in (
                "-acme.myworkdayjobs.com",
                "acme-.myworkdayjobs.com",
                "acme.wd5x.myworkdayjobs.com",
                "acme.extra.myworkdayjobs.com",
                "acme.myworkdayjobs.com.evil.invalid",
            ):
                with self.subTest(host=host):
                    self.assertFalse(client.allowed(
                        f"https://{host}/External/job/42"))
        finally:
            client.close()

        long_label = "tenant-" + "a" * 74
        self.assertIsNone(_ats_tenant_for_url(
            f"{long_label}.myworkdayjobs.com", "/External/job/42",
            [dict(tenant, tenant_identifier=long_label)],
        ))

    def test_unrecognized_shared_host_tenant_structure_is_not_authority(self):
        client = RouteRedirectProbeClient("https://board.example/jobs/42",
            verified_domains=[], ats_tenants=[dict(VERIFIED_TENANTS[0], provider="icims")])
        try:
            self.assertFalse(client.allowed("https://jobs.icims.com/other/acme/42"))
        finally:
            client.close()

    def test_workable_shared_board_prefix_is_not_an_employer_tenant(self):
        for tenant in ("view", "company"):
            with self.subTest(tenant=tenant):
                client = RouteRedirectProbeClient("https://board.example/jobs/42",
                    verified_domains=[], ats_tenants=[dict(VERIFIED_TENANTS[0],
                        provider="workable", tenant_identifier=tenant)])
                try:
                    self.assertFalse(client.allowed(
                        f"https://jobs.workable.com/{tenant}/other-company/job-42"))
                finally:
                    client.close()

    def test_greenhouse_tenant_must_be_the_structural_board_identity(self):
        client = RouteRedirectProbeClient('https://board.example/redirect/1',
            verified_domains=[], ats_tenants=[{**VERIFIED_TENANTS[0], 'board_identifier': '42'}])
        try:
            for host in ('boards.greenhouse.io', 'job-boards.greenhouse.io'):
                self.assertTrue(client.allowed(f'https://{host}/acme'))
                self.assertTrue(client.allowed(f'https://{host}/acme/jobs/42'))
                for path in ('/other/jobs/42', '/other/jobs/acme', '/other/acme/jobs/42',
                             '/other/jobs/acme-board', '/acme/../other/jobs/42',
                             '/acme/%2e%2e/other/jobs/42', '/acme%2fother/jobs/42'):
                    with self.subTest(host=host, path=path):
                        self.assertFalse(client.allowed(f'https://{host}{path}'))
        finally:
            client.close()

    def test_redirect_cannot_fetch_or_report_another_greenhouse_board(self):
        source = 'https://board.example/redirect/1'
        target = 'https://boards.greenhouse.io/other/jobs/acme'
        fetched = []
        def request_once(client, url, deadline):
            fetched.append(url)
            return httpx.Response(302, headers={'location': target},
                                  request=httpx.Request('GET', url))
        with patch.object(RouteRedirectProbeClient, '_load_robots'), \
                patch.object(RouteRedirectProbeClient, '_request_once', request_once), \
                patch('services.company_discovery.public_client.MIN_REQUEST_INTERVAL', 0):
            result = resolve_aggregator_redirect(source, verified_domains=[],
                                                 ats_tenants=VERIFIED_TENANTS)
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertNotIn('candidate_url', result)
        self.assertEqual(fetched, [source])

    def test_lever_route_requires_exact_regional_site_even_with_generic_metadata(self):
        for region, host, other in [('global','jobs.lever.co','jobs.eu.lever.co'),
                                     ('eu','jobs.eu.lever.co','jobs.lever.co')]:
            with self.subTest(region=region):
                client = RouteRedirectProbeClient('https://jobs.example/redirect/42',
                    verified_domains=[], ats_tenants=[dict(VERIFIED_TENANTS[0],
                        provider='lever',tenant_identifier=region+':acme',
                        organization_identifier=region,board_identifier='acme')])
                try:
                    self.assertTrue(client.allowed(f'https://{host}/acme/00000000-0000-0000-0000-000000000001'))
                    for bad in [f'https://{other}/acme/42',f'https://{host}/other/acme',
                                f'https://{host}/other/{region}',f'https://{host}.evil.invalid/acme/42',
                                f'https://{host}:443/acme/00000000-0000-0000-0000-000000000001']:
                        self.assertFalse(client.allowed(bad),bad)
                finally:
                    client.close()

    def test_probe_only_allows_the_source_and_verified_employer_or_ats_destinations(self):
        client = RouteRedirectProbeClient(
            "https://jobs.example/redirect/42",
            verified_domains=["acme.example"],
            ats_tenants=VERIFIED_TENANTS,
        )
        self.assertTrue(client.allowed("https://jobs.example/redirect/42"))
        self.assertTrue(client.allowed("https://careers.acme.example/jobs/42"))
        self.assertTrue(client.allowed("https://boards.greenhouse.io/acme/jobs/42"))
        self.assertFalse(client.allowed("https://boards.greenhouse.io/other/jobs/42"))
        self.assertFalse(client.allowed("https://evil.example/jobs/42"))
        self.assertFalse(client.allowed("http://careers.acme.example/jobs/42"))
        self.assertFalse(client.allowed("https://127.0.0.1/jobs/42"))
        client.close()
        invalid_tenant = RouteRedirectProbeClient(
            "https://jobs.example/redirect/42", verified_domains=[],
            ats_tenants=[{**VERIFIED_TENANTS[0], "confidence": 1.01}],
        )
        self.assertFalse(invalid_tenant.allowed("https://boards.greenhouse.io/acme/jobs/42"))
        invalid_tenant.close()

    def test_redirect_to_verified_ats_returns_a_sanitized_candidate_without_persisting_it(self):
        route_url = "https://jobs.example/redirect/42?private=token"
        destination = "https://boards.greenhouse.io/acme/jobs/42?gh_src=private"
        def response(status, url, location=None):
            headers = {"location": location} if location else {}
            return httpx.Response(status, headers=headers, request=httpx.Request("GET", url))

        def request_once(client, url, deadline):
            return response(302, url, destination) if url == route_url else response(200, url)

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
             patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
             patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                route_url, verified_domains=["acme.example"], ats_tenants=VERIFIED_TENANTS
            )

        self.assertEqual(result, {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://boards.greenhouse.io/acme/jobs/42",
            "provider": "greenhouse",
            "tenant": "acme",
        })

    def test_redirect_to_unverified_public_destination_fails_closed(self):
        route_url = "https://jobs.example/redirect/42"
        destination = "https://unverified.example/collect"
        def request_once(client, url, deadline):
            return httpx.Response(302, headers={"location": destination},
                                  request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
             patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
             patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                route_url, verified_domains=["acme.example"], ats_tenants=VERIFIED_TENANTS
            )
        self.assertEqual(result["status"], "BLOCKED")
        self.assertNotIn("candidate_url", result)

    def test_route_without_a_redirect_is_unresolved(self):
        route_url = "https://jobs.example/listing/42"

        def request_once(client, url, deadline):
            return httpx.Response(200, request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
             patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
             patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                route_url, verified_domains=["acme.example"], ats_tenants=VERIFIED_TENANTS
            )
        self.assertEqual(result, {"status": "UNRESOLVED"})

    def test_verified_destination_robots_denial_blocks_the_route_check(self):
        client = RouteRedirectProbeClient(
            "https://jobs.example/redirect/42",
            verified_domains=[], ats_tenants=VERIFIED_TENANTS,
        )
        target = "https://boards.greenhouse.io/acme/jobs/42"
        denied = httpx.Response(403, request=httpx.Request("GET", "https://boards.greenhouse.io/robots.txt"))
        with patch.object(client, "_request_once", return_value=denied):
            with self.assertRaisesRegex(PublicFetchError, "ROBOTS_DENIED"):
                client._robots_for(target, client._deadline)
        client.close()


if __name__ == "__main__":
    unittest.main()
