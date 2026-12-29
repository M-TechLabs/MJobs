"""Unit coverage for Workable/Recruitee route-intent admission (issue #71)."""
import unittest
from unittest.mock import patch

import httpx

from services.company_discovery.ats_enrollment import route_intent_collector_endpoint
from services.company_discovery.ats_provider_contracts import PUBLIC_ATS_PROVIDER_REGISTRY
from services.company_discovery.requests import _validate_blocked_ats_hint
from services.company_discovery.verified_route_intents import (
    COLLECTOR_PROVIDERS,
    DISCOVERY_PROVIDERS,
)
from services.dedupe.route_redirects import (
    RouteRedirectProbeClient,
    blocked_ats_hint_from_url,
    qualified_ats_tenant,
    resolve_aggregator_redirect,
)
from services.discovery.sources import recruitee, smartrecruiters, workable


def _tenant(provider, identifier, **overrides):
    row = {
        "provider": provider,
        "tenant_identifier": identifier,
        "organization_identifier": "",
        "board_identifier": "",
        "confidence": 0.95,
        "evidence": ["PUBLIC_API_BOARD"],
    }
    row.update(overrides)
    return row


class WorkableRouteIntentAdmission71Tests(unittest.TestCase):
    def test_workable_url_helpers_validate_exact_public_tenant(self):
        self.assertEqual(
            workable.tenant_from_url("https://apply.workable.com/Acme/j/ABC123"),
            "acme",
        )
        self.assertEqual(
            workable.tenant_from_url("https://apply.workable.com/Acme/"), "acme",
        )
        self.assertEqual(
            workable.listing_url("AcMe", "https://apply.workable.com/Acme/j/ABC123"),
            "https://apply.workable.com/Acme/j/ABC123",
        )
        self.assertIsNone(
            workable.listing_url("acme", "https://apply.workable.com/other/j/ABC123"),
        )
        for url in (
            "https://apply.workable.com/acme/j/ABC123?utm_source=agg",
            "https://apply.workable.com/acme/j/ABC123#frag",
            "https://apply.workable.com/acme/../other",
            "https://apply.workable.com/acme/%2e%2e/other",
            "https://apply.workable.com/acme//j/ABC123",
            "https://apply.workable.com/",
            "https://apply.workable.com/j/ABC123",
            "https://apply.workable.com/www",
            "https://apply.workable.com/apply/j/ABC123",
            "https://apply.workable.com:8443/acme/j/ABC123",
            "http://apply.workable.com/acme/j/ABC123",
            "https://user:pass@apply.workable.com/acme/j/ABC123",
            "https://apply.workable.com.evil.invalid/acme/j/ABC123",
        ):
            with self.subTest(url=url):
                self.assertIsNone(workable.tenant_from_url(url))
        for invalid in ("", "../x", "www", "apply", "bad!", "a" * 81):
            with self.subTest(tenant=invalid):
                with self.assertRaises(ValueError):
                    workable.listing_url(invalid, "https://apply.workable.com/acme")

    def test_recruitee_host_helpers_validate_exact_tenant_hosts(self):
        self.assertEqual(recruitee.tenant_from_host("Acme.Recruitee.com"), "acme")
        self.assertEqual(
            recruitee.listing_url("AcMe", "https://Acme.recruitee.com/o/platform-engineer"),
            "https://acme.recruitee.com/o/platform-engineer",
        )
        self.assertEqual(
            recruitee.listing_url("acme", "https://acme.recruitee.com/"),
            "https://acme.recruitee.com/",
        )
        self.assertIsNone(
            recruitee.listing_url("acme", "https://other.recruitee.com/o/role"),
        )
        for host in (
            "recruitee.com",
            ".recruitee.com",
            "www.recruitee.com",
            "a.b.recruitee.com",
            "acme.recruitee.com.evil.invalid",
            "acme.recruitee.com.",
        ):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    recruitee.tenant_from_host(host)
        for url in (
            "https://acme.recruitee.com/o/platform-engineer?utm_source=agg",
            "https://acme.recruitee.com/o/platform-engineer#frag",
            "http://acme.recruitee.com/o/platform-engineer",
            "https://acme.recruitee.com:8443/o/platform-engineer",
            "https://user:pass@acme.recruitee.com/o/platform-engineer",
            "https://acme.recruitee.com/o/../platform-engineer",
            "https://acme.recruitee.com/o//platform-engineer",
        ):
            with self.subTest(url=url):
                self.assertIsNone(recruitee.listing_url("acme", url))

    def test_probe_allows_only_exact_recruitee_and_workable_tenants(self):
        recruitee_client = RouteRedirectProbeClient(
            "https://board.example/jobs/42", verified_domains=[],
            ats_tenants=[_tenant("recruitee", "acme")],
        )
        try:
            for url in (
                "https://acme.recruitee.com/",
                "https://acme.recruitee.com/o/platform-engineer",
                "https://acme.recruitee.com/routesave/jobs/77",
            ):
                with self.subTest(url=url):
                    self.assertTrue(recruitee_client.allowed(url))
            for url in (
                "https://other.recruitee.com/o/platform-engineer",
                "https://a.acme.recruitee.com/o/platform-engineer",
                "https://recruitee.com/o/platform-engineer",
                "https://www.recruitee.com/o/platform-engineer",
                "https://acme.recruitee.com.evil.invalid/o/platform-engineer",
                "http://acme.recruitee.com/o/platform-engineer",
                "https://acme.recruitee.com:8443/o/platform-engineer",
                "https://acme.recruitee.com/o/../other",
                "https://acme.recruitee.com/o/%2e%2e/other",
            ):
                with self.subTest(url=url):
                    self.assertFalse(recruitee_client.allowed(url))
        finally:
            recruitee_client.close()

        workable_client = RouteRedirectProbeClient(
            "https://board.example/jobs/42", verified_domains=[],
            ats_tenants=[_tenant("workable", "AcMe")],
        )
        try:
            self.assertTrue(
                workable_client.allowed("https://apply.workable.com/acme/j/ABC123"),
            )
            for url in (
                "https://apply.workable.com/other/j/ABC123",
                "https://jobs.workable.com/acme/j/ABC123",
            ):
                with self.subTest(url=url):
                    self.assertFalse(workable_client.allowed(url))
        finally:
            workable_client.close()

        reserved = RouteRedirectProbeClient(
            "https://board.example/jobs/42", verified_domains=[],
            ats_tenants=[_tenant("workable", "www")],
        )
        try:
            self.assertFalse(
                reserved.allowed("https://apply.workable.com/www/j/ABC123"),
            )
        finally:
            reserved.close()

    def test_qualified_ats_tenant_canonicalizes_workable_and_recruitee(self):
        self.assertEqual(
            qualified_ats_tenant(
                "https://apply.workable.com/Acme/j/ABC123",
                [_tenant("workable", "AcMe")],
            ),
            {"provider": "workable", "tenant": "acme"},
        )
        self.assertIsNone(qualified_ats_tenant(
            "https://apply.workable.com/apply/j/ABC123",
            [_tenant("workable", "apply")],
        ))
        self.assertEqual(
            qualified_ats_tenant(
                "https://Acme.recruitee.com/o/platform-engineer",
                [_tenant("recruitee", "AcMe")],
            ),
            {"provider": "recruitee", "tenant": "acme"},
        )
        self.assertIsNone(qualified_ats_tenant(
            "https://other.recruitee.com/o/platform-engineer",
            [_tenant("recruitee", "acme")],
        ))
        self.assertIsNone(qualified_ats_tenant(
            "https://www.recruitee.com/o/platform-engineer",
            [_tenant("recruitee", "www")],
        ))

    def test_redirect_resolves_sanitized_recruitee_tenant_host(self):
        source = "https://board.example/redirect/42?private=token"
        destination = "https://acme.recruitee.com/o/platform-engineer?utm_source=agg"
        fetched = []

        def request_once(client, url, deadline):
            fetched.append(url)
            if url == source:
                return httpx.Response(
                    302, headers={"location": destination},
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(200, request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_robots_for", return_value=None), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source, verified_domains=[],
                ats_tenants=[_tenant("recruitee", "acme")],
            )
        self.assertEqual(fetched, [source, destination])
        self.assertEqual(result, {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://acme.recruitee.com/o/platform-engineer",
            "provider": "recruitee",
            "tenant": "acme",
        })

    def test_blocked_redirect_hints_cover_recruitee_and_reject_reserved_workable(self):
        source = "https://board.example/redirect/1"
        target = "https://Acme.recruitee.com/o/platform-engineer?utm_source=agg"

        def request_once(client, url, deadline):
            return httpx.Response(
                302, headers={"location": target},
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source, verified_domains=[], ats_tenants=[_tenant("greenhouse", "acme")],
                include_ats_hint=True,
            )
        expected_hint = {
            "provider": "recruitee",
            "tenant": "acme",
            "host": "acme.recruitee.com",
            "candidate_url": "https://acme.recruitee.com/o/platform-engineer",
            "verified": False,
        }
        self.assertEqual(result, {
            "status": "BLOCKED",
            "reason": "REDIRECT_BLOCKED",
            "ats_hint": expected_hint,
        })
        self.assertEqual(
            blocked_ats_hint_from_url(expected_hint["candidate_url"]),
            expected_hint,
        )
        self.assertEqual(_validate_blocked_ats_hint(expected_hint), expected_hint)
        for bad in (
            "https://apply.workable.com/www/j/ABC123",
            "https://apply.workable.com/apply/j/ABC123",
        ):
            with self.subTest(url=bad):
                self.assertIsNone(blocked_ats_hint_from_url(bad))
        for location in (
            "https://www.recruitee.com/o/platform-engineer",
            "https://a.b.recruitee.com/o/platform-engineer",
            "https://acme.recruitee.com.evil.invalid/o/platform-engineer",
            "https://acme.recruitee.com/o/../platform-engineer",
            "http://acme.recruitee.com/o/platform-engineer",
        ):
            with self.subTest(location=location):
                def redirect_to(location):
                    def request_once(client, url, deadline):
                        return httpx.Response(
                            302, headers={"location": location},
                            request=httpx.Request("GET", url),
                        )
                    return request_once
                with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                        patch.object(RouteRedirectProbeClient, "_request_once",
                                     redirect_to(location)), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    blocked = resolve_aggregator_redirect(
                        source, verified_domains=[],
                        ats_tenants=[_tenant("greenhouse", "acme")],
                        include_ats_hint=True,
                    )
                self.assertEqual(
                    blocked, {"status": "BLOCKED", "reason": "REDIRECT_BLOCKED"},
                )


class SmartRecruitersRouteIntentAdmission71Tests(unittest.TestCase):
    def test_smartrecruiters_helpers_validate_exact_public_tenant(self):
        self.assertEqual(smartrecruiters.tenant_identifier("AcMe_Co-1"), "acme_co-1")
        self.assertEqual(
            smartrecruiters.endpoint("AcMe"),
            "https://api.smartrecruiters.com/v1/companies/acme/postings",
        )
        for invalid in ("", "../x", "a/b", "bad!", "a" * 81):
            with self.subTest(tenant=invalid):
                with self.assertRaises(ValueError):
                    smartrecruiters.tenant_identifier(invalid)

    def test_probe_allows_only_exact_smartrecruiters_tenant(self):
        client = RouteRedirectProbeClient(
            "https://board.example/jobs/42", verified_domains=[],
            ats_tenants=[_tenant("smartrecruiters", "AcMe")],
        )
        try:
            for url in (
                "https://jobs.smartrecruiters.com/acme/743999123456789-role",
                "https://jobs.smartrecruiters.com/AcMe/743999123456789-role",
                "https://jobs.smartrecruiters.com/acme/jobs/77",
            ):
                with self.subTest(url=url):
                    self.assertTrue(client.allowed(url))
            for url in (
                "https://jobs.smartrecruiters.com/other/743999123456789-role",
                "https://api.smartrecruiters.com/v1/companies/acme/postings",
                "https://jobs.smartrecruiters.com.evil.invalid/acme/743999123456789-role",
                "http://jobs.smartrecruiters.com/acme/743999123456789-role",
                "https://jobs.smartrecruiters.com:8443/acme/743999123456789-role",
                "https://jobs.smartrecruiters.com/acme/../other",
                "https://jobs.smartrecruiters.com/acme/%2e%2e/other",
            ):
                with self.subTest(url=url):
                    self.assertFalse(client.allowed(url))
        finally:
            client.close()

    def test_qualified_ats_tenant_requires_strong_matching_smartrecruiters_evidence(self):
        url = "https://jobs.smartrecruiters.com/AcMe/743999123456789-role"
        self.assertEqual(
            qualified_ats_tenant(url, [_tenant("smartrecruiters", "AcMe")]),
            {"provider": "smartrecruiters", "tenant": "AcMe"},
        )
        self.assertIsNone(qualified_ats_tenant(
            "https://jobs.smartrecruiters.com/other/743999123456789-role",
            [_tenant("smartrecruiters", "acme")],
        ))
        self.assertIsNone(qualified_ats_tenant(
            url, [_tenant("smartrecruiters", "acme", confidence=0.74)],
        ))
        self.assertIsNone(qualified_ats_tenant(
            url, [_tenant("smartrecruiters", "acme", evidence=[])],
        ))

    def test_redirect_resolves_sanitized_smartrecruiters_route(self):
        source = "https://board.example/redirect/99?private=token"
        destination = "https://jobs.smartrecruiters.com/acme/743999123456789-role?utm=1"
        fetched = []

        def request_once(client, url, deadline):
            fetched.append(url)
            if url == source:
                return httpx.Response(
                    302, headers={"location": destination},
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(200, request=httpx.Request("GET", url))

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_robots_for", return_value=None), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source, verified_domains=[],
                ats_tenants=[_tenant("smartrecruiters", "acme")],
            )
        self.assertEqual(fetched, [source, destination])
        self.assertEqual(result, {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://jobs.smartrecruiters.com/acme/743999123456789-role",
            "provider": "smartrecruiters",
            "tenant": "acme",
        })

    def test_blocked_redirect_hints_cover_smartrecruiters_and_reject_invalid_targets(self):
        source = "https://board.example/redirect/2"
        target = "https://jobs.smartrecruiters.com/AcMe/743999123456789-role?utm_source=agg"

        def request_once(client, url, deadline):
            return httpx.Response(
                302, headers={"location": target},
                request=httpx.Request("GET", url),
            )

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            result = resolve_aggregator_redirect(
                source, verified_domains=[], ats_tenants=[_tenant("greenhouse", "acme")],
                include_ats_hint=True,
            )
        expected_hint = {
            "provider": "smartrecruiters",
            "tenant": "acme",
            "host": "jobs.smartrecruiters.com",
            "candidate_url": "https://jobs.smartrecruiters.com/AcMe/743999123456789-role",
            "verified": False,
        }
        self.assertEqual(result, {
            "status": "BLOCKED",
            "reason": "REDIRECT_BLOCKED",
            "ats_hint": expected_hint,
        })
        self.assertEqual(
            blocked_ats_hint_from_url(expected_hint["candidate_url"]),
            expected_hint,
        )
        self.assertEqual(_validate_blocked_ats_hint(expected_hint), expected_hint)
        for location in (
            "http://jobs.smartrecruiters.com/acme/743999123456789-role",
            "https://jobs.smartrecruiters.com.evil.invalid/acme/743999123456789-role",
            "https://jobs.smartrecruiters.com/acme/../other",
            "https://api.smartrecruiters.com/v1/companies/acme/postings",
        ):
            with self.subTest(location=location):
                def redirect_to(location):
                    def request_once(client, url, deadline):
                        return httpx.Response(
                            302, headers={"location": location},
                            request=httpx.Request("GET", url),
                        )
                    return request_once
                with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                        patch.object(RouteRedirectProbeClient, "_request_once",
                                     redirect_to(location)), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    blocked = resolve_aggregator_redirect(
                        source, verified_domains=[],
                        ats_tenants=[_tenant("greenhouse", "acme")],
                        include_ats_hint=True,
                    )
                self.assertEqual(
                    blocked, {"status": "BLOCKED", "reason": "REDIRECT_BLOCKED"},
                )

    def test_collector_providers_boundary_and_shared_endpoint_builder(self):
        registered = set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts)
        self.assertEqual(
            registered,
            {"greenhouse", "lever", "recruitee", "smartrecruiters", "workable"},
        )
        self.assertEqual(COLLECTOR_PROVIDERS, registered)
        self.assertEqual(DISCOVERY_PROVIDERS - COLLECTOR_PROVIDERS, {"ashby", "jobvite", "workday"})
        self.assertEqual(
            route_intent_collector_endpoint("recruitee", "acme"),
            "https://acme.recruitee.com/api/offers",
        )
        self.assertEqual(
            route_intent_collector_endpoint("smartrecruiters", "AcMe"),
            "https://api.smartrecruiters.com/v1/companies/acme/postings",
        )
        self.assertEqual(
            route_intent_collector_endpoint("greenhouse", "acme"),
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs",
        )
        self.assertEqual(
            route_intent_collector_endpoint("lever", "global:acme"),
            "https://api.lever.co/v0/postings/acme",
        )
        self.assertEqual(
            route_intent_collector_endpoint("workable", "AcMe"),
            "https://apply.workable.com/api/v1/widget/accounts/acme",
        )
        for provider, tenant in (
            ("workable", "www"),
            ("workable", "../other"),
            ("recruitee", "www"),
            ("smartrecruiters", "../other"),
        ):
            with self.subTest(provider=provider, tenant=tenant):
                with self.assertRaisesRegex(
                    ValueError, "VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED",
                ):
                    route_intent_collector_endpoint(provider, tenant)


if __name__ == "__main__":
    unittest.main()
