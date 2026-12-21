"""Unit tests for opt-in blocked ATS hint derivation (#57)."""
import unittest
from unittest.mock import patch

import httpx

from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.requests import _validate_blocked_ats_hint
from services.dedupe.route_redirects import (
    RouteRedirectProbeClient,
    blocked_ats_hint_from_url,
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


class _RawHeaderHttpResponse:
    status = 302

    def __init__(self, headers):
        self._headers = headers

    def begin(self):
        return None

    def getheaders(self):
        return self._headers

    def read(self, _size):
        return b""


class BlockedAtsHint57Tests(unittest.TestCase):
    def test_ordinary_caller_gets_no_hint_on_blocked_greenhouse_redirect(self):
        source = "https://board.example/redirect/1"
        target = "https://boards.greenhouse.io/other/jobs/42?gh_src=secret_token"

        def request_once(client, url, deadline):
            return httpx.Response(
                302,
                headers={"location": target},
                content=b"sensitive body should never leak",
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source, verified_domains=[], ats_tenants=VERIFIED_TENANTS
            )

        self.assertEqual(result, {"status": "BLOCKED", "reason": "REDIRECT_BLOCKED"})
        self.assertNotIn("ats_hint", result)
        self.assertNotIn("candidate_url", result)

    def test_prior_qualified_tenant_still_resolves_without_hint(self):
        source = "https://board.example/redirect/1?private=1"
        target = "https://boards.greenhouse.io/acme/jobs/42?gh_src=tracking"

        def request_once(client, url, deadline):
            if url == source:
                return httpx.Response(302, headers={"location": target}, request=httpx.Request("GET", url))
            return httpx.Response(200, request=httpx.Request("GET", url))

        for include_ats_hint in (False, True):
            with self.subTest(include_ats_hint=include_ats_hint):
                with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                        patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    result = resolve_aggregator_redirect(
                        source,
                        verified_domains=[],
                        ats_tenants=VERIFIED_TENANTS,
                        include_ats_hint=include_ats_hint,
                    )
                self.assertEqual(result, {
                    "status": "RESOLVED_ATS_ROUTE",
                    "candidate_url": "https://boards.greenhouse.io/acme/jobs/42",
                    "provider": "greenhouse",
                    "tenant": "acme",
                })
                self.assertNotIn("ats_hint", result)

    def test_opt_in_mode_exposes_sanitized_greenhouse_hint_without_destination_egress(self):
        cases = (
            (
                "https://boards.greenhouse.io/Other_Corp/jobs/42?gh_src=secret&utm_source=agg",
                "boards.greenhouse.io",
                "other_corp",
                "https://boards.greenhouse.io/Other_Corp/jobs/42",
            ),
            (
                "https://job-boards.greenhouse.io:443/newco/?utm_medium=referral",
                "job-boards.greenhouse.io",
                "newco",
                "https://job-boards.greenhouse.io/newco/",
            ),
        )
        for target, expected_host, expected_tenant, expected_url in cases:
            with self.subTest(target=target):
                source = "https://board.example/redirect/1"
                fetched = []
                robots_checked = []

                def request_once(client, url, deadline):
                    fetched.append(url)
                    return httpx.Response(
                        302,
                        headers={"location": target},
                        content=b"raw-body-token",
                        request=httpx.Request("GET", url),
                    )

                def robots_for(client, url, deadline):
                    robots_checked.append(url)
                    return None

                with patch.object(RouteRedirectProbeClient, "_robots_for", robots_for), \
                        patch.object(RouteRedirectProbeClient, "_resolve",
                                     side_effect=AssertionError("DNS must not be called")), \
                        patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    result = resolve_aggregator_redirect(
                        source,
                        verified_domains=[],
                        ats_tenants=VERIFIED_TENANTS,
                        include_ats_hint=True,
                    )

                self.assertEqual(fetched, [source])
                self.assertEqual(robots_checked, [source])
                self.assertEqual(result, {
                    "status": "BLOCKED",
                    "reason": "REDIRECT_BLOCKED",
                    "ats_hint": {
                        "provider": "greenhouse",
                        "tenant": expected_tenant,
                        "host": expected_host,
                        "candidate_url": expected_url,
                        "verified": False,
                    },
                })
                serialized = repr(result)
                self.assertNotIn("secret", serialized)
                self.assertNotIn("utm_", serialized)
                self.assertNotIn("raw-body-token", serialized)
                self.assertNotIn(":443", serialized)

    def test_opt_in_mode_derives_hint_after_allowed_same_origin_hop(self):
        source = "https://board.example/redirect/1"
        hop = "https://board.example/redirect/2"
        denied = "https://boards.greenhouse.io/acme-other/jobs/99?gh_src=abc"
        fetched = []

        def request_once(client, url, deadline):
            fetched.append(url)
            if url == source:
                return httpx.Response(302, headers={"location": "/redirect/2"}, request=httpx.Request("GET", url))
            return httpx.Response(302, headers={"location": denied}, request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source,
                verified_domains=[],
                ats_tenants=VERIFIED_TENANTS,
                include_ats_hint=True,
            )

        self.assertEqual(fetched, [source, hop])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "REDIRECT_BLOCKED")
        self.assertEqual(result["ats_hint"], {
            "provider": "greenhouse",
            "tenant": "acme-other",
            "host": "boards.greenhouse.io",
            "candidate_url": "https://boards.greenhouse.io/acme-other/jobs/99",
            "verified": False,
        })

    def test_opt_in_mode_rejects_unsafe_malformed_and_non_canonical_locations(self):
        source = "https://board.example/redirect/1"
        rejected_targets = [
            "http://boards.greenhouse.io/other/jobs/42",
            "https://boards.greenhouse.io:8443/other/jobs/42",
            "https://boards.greenhouse.io:/other/jobs/42",
            "https://user:pass@boards.greenhouse.io/other/jobs/42",
            "https://@boards.greenhouse.io/other/jobs/42",
            "https://boards.greenhouse.io/other/jobs/42#frag",
            "https://boards.greenhouse.io/other/jobs/42#",
            "https://boards.greenhouse.io\\@evil.example/other/jobs/42",
            "https://boards.greenhouse.io./other/jobs/42",
            "https://boards-api.greenhouse.io/other/jobs/42",
            "https://boards.greenhouse.io.evil.invalid/other/jobs/42",
            "https://jobs.lever.co/other/not-a-posting-uuid",
            "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000001/extra",
            "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000001/../apply",
            "https://jobs.ashbyhq.com/",
            "https://jobs.ashbyhq.com/acme//j",
            "https://jobs.ashbyhq.com/acme/../other",
            "https://jobs.ashbyhq.com.evil.invalid/acme",
            "https://jobs.lever.co/acme",
            "https://apply.workable.com/acme%2fother/j/1",
            "https://jobs.smartrecruiters.com/acme#frag",
            "https://jobs.jobvite.com/acme/job/1\r\n",
            "https://acme.wd5.myworkdayjobs.com",
            "https://acme.wd5.myworkdayjobs.com/en-US/External#frag",
            "https://acme.wd5.myworkdayjobs.com.evil.invalid/careers",
            "https://www.myworkdayjobs.com/en-US/External",
            "https://api.myworkdayjobs.com/en-US/External",
            "https://jobs.myworkdayjobs.com/en-US/External",
            "https://wd5.myworkdayjobs.com/en-US/External",
            "https://jobs.icims.com/acme/jobs/1",
            "https://boards.greenhouse.io/other/jobs/acme",
            "https://boards.greenhouse.io/other/jobs/42/apply",
            "https://boards.greenhouse.io/embed/job_board?for=other",
            "https://boards.greenhouse.io/embed",
            "https://boards.greenhouse.io/other/../evil/jobs/42",
            "https://boards.greenhouse.io/other/%2e%2e/evil/jobs/42",
            "https://boards.greenhouse.io/other%2fevil/jobs/42",
            "https://boards.greenhouse.io/other/jobs/42?x=" + ("a" * 2000),
            "https://boards.greenhouse.io/other/jobs/42\r\n",
            "https://boards.greenhouse.io/other jobs/42",
        ]
        for target in rejected_targets:
            with self.subTest(target=target):
                def request_once(client, url, deadline, _target=target):
                    return httpx.Response(
                        302,
                        headers={"location": _target},
                        request=httpx.Request("GET", url),
                    )

                with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                        patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    result = resolve_aggregator_redirect(
                        source,
                        verified_domains=[],
                        ats_tenants=VERIFIED_TENANTS,
                        include_ats_hint=True,
                    )

                self.assertEqual(result, {"status": "BLOCKED", "reason": "REDIRECT_BLOCKED"})
                self.assertNotIn("ats_hint", result)

    def test_blocked_hint_validation_rejects_tampered_values(self):
        good = {
            "provider": "greenhouse",
            "tenant": "acme",
            "host": "boards.greenhouse.io",
            "candidate_url": "https://boards.greenhouse.io/acme/jobs/42",
            "verified": False,
        }
        self.assertEqual(_validate_blocked_ats_hint(good)["tenant"], "acme")
        tampered = [
            {**good, "provider": "lever"},
            {**good, "tenant": "other"},
            {**good, "host": "job-boards.greenhouse.io"},
            {**good, "candidate_url": "https://boards.greenhouse.io/other/jobs/42"},
            {**good, "candidate_url": "https://boards.greenhouse.io/acme/jobs/42?x=1"},
            {**good, "candidate_url": "https://boards.greenhouse.io:443/acme/jobs/42"},
            {**good, "verified": True},
            {**good, "extra": True},
            {
                "provider": "lever",
                "tenant": "global:acme",
                "host": "jobs.lever.co",
                "candidate_url": "https://jobs.lever.co/global:acme/00000000-0000-0000-0000-000000000001",
                "verified": False,
            },
        ]
        for hint in tampered:
            with self.subTest(hint=hint):
                with self.assertRaises(ValueError):
                    _validate_blocked_ats_hint(hint)

    def test_opt_in_mode_exposes_sanitized_hints_for_structurally_qualified_providers(self):
        source = "https://board.example/redirect/1"
        cases = (
            (
                "https://jobs.lever.co/Acme/00000000-0000-0000-0000-0000000000AB?utm_source=agg",
                "lever", "global:acme", "jobs.lever.co",
                "https://jobs.lever.co/acme/00000000-0000-0000-0000-0000000000ab",
            ),
            (
                "https://jobs.eu.lever.co/acme/00000000-0000-0000-0000-0000000000ab/apply",
                "lever", "eu:acme", "jobs.eu.lever.co",
                "https://jobs.eu.lever.co/acme/00000000-0000-0000-0000-0000000000ab",
            ),
            (
                "https://jobs.ashbyhq.com/Acme/abc?utm_source=agg",
                "ashby", "acme", "jobs.ashbyhq.com",
                "https://jobs.ashbyhq.com/Acme/abc",
            ),
            (
                "https://apply.workable.com/acme/j/123?utm_source=agg",
                "workable", "acme", "apply.workable.com",
                "https://apply.workable.com/acme/j/123",
            ),
            (
                "https://jobs.smartrecruiters.com/Acme/123?utm_source=agg",
                "smartrecruiters", "acme", "jobs.smartrecruiters.com",
                "https://jobs.smartrecruiters.com/Acme/123",
            ),
            (
                "https://jobs.jobvite.com/acme/job/123?utm_source=agg",
                "jobvite", "acme", "jobs.jobvite.com",
                "https://jobs.jobvite.com/acme/job/123",
            ),
            (
                "https://acme.wd5.myworkdayjobs.com/en-US/External?utm_source=agg",
                "workday", "acme", "acme.wd5.myworkdayjobs.com",
                "https://acme.wd5.myworkdayjobs.com/en-US/External",
            ),
            (
                "https://acme.myworkdayjobs.com/careers",
                "workday", "acme", "acme.myworkdayjobs.com",
                "https://acme.myworkdayjobs.com/careers",
            ),
        )
        for target, provider, tenant, host, candidate_url in cases:
            with self.subTest(target=target):
                fetched = []
                robots_checked = []

                def request_once(client, url, deadline, _target=target):
                    fetched.append(url)
                    return httpx.Response(
                        302,
                        headers={"location": _target},
                        content=b"raw-body-token",
                        request=httpx.Request("GET", url),
                    )

                def robots_for(client, url, deadline):
                    robots_checked.append(url)
                    return None

                with patch.object(RouteRedirectProbeClient, "_robots_for", robots_for), \
                        patch.object(RouteRedirectProbeClient, "_resolve",
                                     side_effect=AssertionError("DNS must not be called")), \
                        patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    result = resolve_aggregator_redirect(
                        source,
                        verified_domains=[],
                        ats_tenants=VERIFIED_TENANTS,
                        include_ats_hint=True,
                    )

                self.assertEqual(fetched, [source])
                self.assertEqual(robots_checked, [source])
                self.assertEqual(result, {
                    "status": "BLOCKED",
                    "reason": "REDIRECT_BLOCKED",
                    "ats_hint": {
                        "provider": provider,
                        "tenant": tenant,
                        "host": host,
                        "candidate_url": candidate_url,
                        "verified": False,
                    },
                })
                serialized = repr(result)
                self.assertNotIn("utm_", serialized)
                self.assertNotIn("raw-body-token", serialized)
                self.assertEqual(blocked_ats_hint_from_url(candidate_url), result["ats_hint"])

    def test_canonical_hint_reader_rejects_non_canonical_persisted_urls(self):
        for url in (
            "https://boards.greenhouse.io/other/jobs/42?gh_src=secret",
            "https://boards.greenhouse.io:443/other/jobs/42",
            "https://BOARDS.greenhouse.io/other/jobs/42",
            "https://jobs.ashbyhq.com/",
            "https://jobs.icims.com/other/jobs/42",
            "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000001/apply",
            "http://jobs.ashbyhq.com/other/1",
        ):
            with self.subTest(url=url):
                self.assertIsNone(blocked_ats_hint_from_url(url))

    def test_duplicate_location_headers_are_blocked_without_hint(self):
        source = "https://board.example/redirect/1"

        def request_once(client, url, deadline):
            return httpx.Response(
                302,
                headers=[
                    ("location", "https://boards.greenhouse.io/other/jobs/42"),
                    ("location", "https://evil.example/collect"),
                ],
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source,
                verified_domains=[],
                ats_tenants=VERIFIED_TENANTS,
                include_ats_hint=True,
            )

        self.assertEqual(result, {"status": "BLOCKED", "reason": "REDIRECT_BLOCKED"})
        self.assertNotIn("ats_hint", result)

    def test_public_client_preserves_duplicate_location_headers_for_blocking(self):
        client = PublicCompanyClient("https://board.example/redirect/1")
        try:
            raw_headers = [
                ("Location", "https://board.example/safe"),
                ("location", "https://evil.example/collect"),
            ]
            fake_response = _RawHeaderHttpResponse(raw_headers)
            response = httpx.Response(
                fake_response.status,
                headers=fake_response.getheaders(),
                content=b"",
                request=httpx.Request("GET", "https://board.example/redirect/1"),
            )
            with patch.object(client, "_load_robots"), \
                    patch.object(client, "_request_once", return_value=response):
                with self.assertRaisesRegex(PublicFetchError, "REDIRECT_BLOCKED"):
                    client.get("https://board.example/redirect/1")
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
