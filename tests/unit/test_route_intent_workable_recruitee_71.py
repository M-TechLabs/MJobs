"""Unit coverage for Workable/Recruitee route-intent admission (issue #71)."""
import unittest
from unittest.mock import patch

import httpx

from services.company_discovery.requests import _validate_blocked_ats_hint
from services.dedupe.route_redirects import (
    RouteRedirectProbeClient,
    blocked_ats_hint_from_url,
    qualified_ats_tenant,
    resolve_aggregator_redirect,
)
from services.discovery.sources import recruitee, workable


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


if __name__ == "__main__":
    unittest.main()
