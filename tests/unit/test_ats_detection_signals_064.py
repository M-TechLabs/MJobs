"""MJ-REQ-064: all declared ATS detection signals through the normal detector entry.

Only synthetic fixtures and caller-supplied, already-authorized capture metadata
are used. No network access, provider traffic, credentials or live probing is
performed or required by these tests.
"""
from types import SimpleNamespace
import unittest

from services.ats_detection.detector import (
    DETECTION_SIGNALS,
    detect_ats,
)
from services.ats_detection.providers import (
    ADP_RECRUITING_ADAPTER,
    APPLICANTPRO_ADAPTER,
    ASHBY_ADAPTER,
    BAMBOOHR_ADAPTER,
    BREEZY_ADAPTER,
    DAYFORCE_ADAPTER,
    GREENHOUSE_ADAPTER,
    ICIMS_ADAPTER,
    JAZZHR_ADAPTER,
    JOBVITE_ADAPTER,
    LEVER_ADAPTER,
    NEOGOV_ADAPTER,
    ORACLE_TALEO_ADAPTER,
    PAYCOM_ADAPTER,
    PAYLOCITY_ADAPTER,
    RECRUITEE_ADAPTER,
    SMARTRECRUITERS_ADAPTER,
    SUCCESSFACTORS_ADAPTER,
    TEAMTAILOR_ADAPTER,
    UKG_ADAPTER,
    WORKABLE_ADAPTER,
    WORKDAY_ADAPTER,
)

ADAPTERS = (
    GREENHOUSE_ADAPTER,
    LEVER_ADAPTER,
    ASHBY_ADAPTER,
    SMARTRECRUITERS_ADAPTER,
    WORKABLE_ADAPTER,
    WORKDAY_ADAPTER,
    JOBVITE_ADAPTER,
    BAMBOOHR_ADAPTER,
    RECRUITEE_ADAPTER,
    TEAMTAILOR_ADAPTER,
    BREEZY_ADAPTER,
    ICIMS_ADAPTER,
    ORACLE_TALEO_ADAPTER,
    SUCCESSFACTORS_ADAPTER,
    DAYFORCE_ADAPTER,
    ADP_RECRUITING_ADAPTER,
    JAZZHR_ADAPTER,
    APPLICANTPRO_ADAPTER,
    UKG_ADAPTER,
    PAYCOM_ADAPTER,
    PAYLOCITY_ADAPTER,
    NEOGOV_ADAPTER,
)

GENERIC = "https://careers.acme.example/jobs"

# The ten literal signals in issue #65. Each case is exercised through the real
# normal entry point, detect_ats(url, html, redirect_chain=..., observed_endpoints=...).
LITERAL_SIGNAL_CASES = (
    (
        "hostname",
        dict(visible_careers_url="https://boards.greenhouse.io/acme"),
        "greenhouse",
        "HOSTNAME",
    ),
    (
        "redirect chain",
        dict(visible_careers_url=GENERIC, redirect_chain=[
            "https://acme.wd5.myworkdayjobs.com/External/job/US/Analyst_R123"]),
        "workday",
        "REDIRECT_HOSTNAME",
    ),
    (
        "URL structure",
        dict(visible_careers_url=GENERIC, redirect_chain=[
            "https://acme.myworkdayjobs.com/wday/cxs/acme/External/jobs"]),
        "workday",
        "URL_STRUCTURE",
    ),
    (
        "HTML signatures",
        dict(visible_careers_url=GENERIC, html='<div id="grnhse_app"></div>'),
        "greenhouse",
        "HTML_SIGNATURE",
    ),
    (
        "script URLs",
        dict(visible_careers_url=GENERIC, html='<script src="https://jobs.lever.co/acme/widget.js"></script>'),
        "lever",
        "SCRIPT_URL",
    ),
    (
        "embedded widget configuration",
        dict(visible_careers_url=GENERIC, html='<div data-ats-provider="SmartRecruiters"></div>'),
        "smartrecruiters",
        "EMBEDDED_CONFIGURATION",
    ),
    (
        "structured metadata",
        dict(visible_careers_url=GENERIC,
             html='<script type="application/ld+json">{"atsProvider":"Workday"}</script>'),
        "workday",
        "STRUCTURED_METADATA",
    ),
    (
        "public API patterns",
        dict(visible_careers_url=GENERIC,
             html='<script src="https://api.smartrecruiters.com/v1/companies/acme/postings"></script>'),
        "smartrecruiters",
        "PUBLIC_API",
    ),
    (
        "form signatures",
        dict(visible_careers_url=GENERIC, html='<form action="https://jobs.lever.co/acme/apply"></form>'),
        "lever",
        "FORM_ACTION",
    ),
    (
        "network-visible public endpoints",
        dict(visible_careers_url=GENERIC,
             html='<link rel="preconnect" href="https://boards.greenhouse.io">'),
        "greenhouse",
        "NETWORK_ENDPOINT",
    ),
)


class AtsDetectionSignals064Tests(unittest.TestCase):
    def test_all_ten_literal_issue_signals_are_produced_through_normal_entry(self):
        self.assertEqual(
            {
                "hostname", "redirect chain", "URL structure", "HTML signatures",
                "script URLs", "embedded widget configuration", "structured metadata",
                "public API patterns", "form signatures", "network-visible public endpoints",
            },
            {case[0] for case in LITERAL_SIGNAL_CASES},
        )
        for label, kwargs, provider, evidence in LITERAL_SIGNAL_CASES:
            with self.subTest(signal=label):
                result = detect_ats(**kwargs)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, provider)
                self.assertIn(evidence, result.evidence)
                self.assertIn(evidence, DETECTION_SIGNALS)
                self.assertFalse(result.application_supported)
                self.assertEqual(result.support_status, "UNSUPPORTED")
                self.assertEqual(result.visible_careers_url, kwargs["visible_careers_url"])

    def test_evidence_round_trips_to_provider_declarations_and_signal_labels(self):
        for label, kwargs, provider, evidence in LITERAL_SIGNAL_CASES:
            with self.subTest(signal=label):
                result = detect_ats(**kwargs)
                adapter = next(item for item in ADAPTERS if item.provider_id == provider)
                self.assertIn(evidence, adapter.detection_evidence)
                self.assertTrue(set(result.evidence) <= adapter.detection_evidence)
                self.assertTrue(set(result.evidence) <= DETECTION_SIGNALS)
                self.assertEqual(result.evidence, tuple(sorted(result.evidence)))
                self.assertEqual(result.evidence, result.candidates[0].evidence)

    def test_every_declared_provider_has_html_signature_tokens_and_evidence(self):
        for adapter in ADAPTERS:
            with self.subTest(provider=adapter.provider_id):
                self.assertTrue(adapter.html_signature_tokens)
                self.assertIn("HTML_SIGNATURE", adapter.detection_evidence)
                for token in adapter.html_signature_tokens:
                    result = detect_ats(GENERIC, f'<div id="{token}"></div>')
                    self.assertEqual(result.status, "MATCH")
                    self.assertEqual(result.provider, adapter.provider_id)
                    self.assertIn("HTML_SIGNATURE", result.evidence)

    def test_html_signatures_for_previously_undeclared_provider_families(self):
        for adapter in ADAPTERS:
            token = sorted(adapter.html_signature_tokens)[0]
            for markup in (f'<div id="{token}"></div>',
                           f'<main class="{token}"></main>'):
                with self.subTest(provider=adapter.provider_id, markup=markup):
                    result = detect_ats(GENERIC, markup)
                    self.assertEqual(result.status, "MATCH")
                    self.assertEqual(result.provider, adapter.provider_id)
                    self.assertIn("HTML_SIGNATURE", result.evidence)

    def test_html_signature_tokens_stay_exact_structural_tokens(self):
        for adapter in ADAPTERS:
            token = sorted(adapter.html_signature_tokens)[0]
            for markup in (
                f"<p>{adapter.provider_id} is our ATS</p>",
                f'<div class="custom-{token}-wrapper"></div>',
                f'<div data-ats="{token}"></div>',
            ):
                with self.subTest(provider=adapter.provider_id, markup=markup):
                    result = detect_ats(GENERIC, markup)
                    self.assertNotIn("HTML_SIGNATURE", result.evidence)

    def test_network_visible_endpoints_come_from_captured_html_resource_hints(self):
        for rel, href, provider in (
            ("preconnect", "https://boards.greenhouse.io", "greenhouse"),
            ("dns-prefetch", "https://jobs.lever.co", "lever"),
            ("preload", "https://jobs.ashbyhq.com/acme/embed.js", "ashby"),
            ("modulepreload", "https://api.smartrecruiters.com/v1/companies/acme", "smartrecruiters"),
            ("prefetch", "https://acme.workable.com/api/jobs", "workable"),
        ):
            with self.subTest(rel=rel, provider=provider):
                result = detect_ats(GENERIC, f'<link rel="{rel}" href="{href}">')
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, provider)
                self.assertIn("NETWORK_ENDPOINT", result.evidence)
                self.assertFalse(result.application_supported)

    def test_network_visible_endpoints_include_captured_embedded_frames(self):
        for tag, attribute, url, provider in (
            ("iframe", "src", "https://acme.bamboohr.com/careers/list.php", "bamboohr"),
            ("object", "data", "https://acme.recruitee.com/o/jobs", "recruitee"),
            ("embed", "src", "https://acme.teamtailor.com/jobs", "teamtailor"),
        ):
            with self.subTest(tag=tag, provider=provider):
                result = detect_ats(GENERIC, f'<{tag} {attribute}="{url}"></{tag}>')
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, provider)
                self.assertIn("NETWORK_ENDPOINT", result.evidence)

    def test_network_endpoints_from_already_captured_authorized_metadata(self):
        # A bounded, caller-supplied capture projection: strings or {"url": ...}
        # records already obtained by an authorized transport. Nothing is fetched.
        result = detect_ats(
            GENERIC,
            "",
            observed_endpoints=[
                "https://boards.greenhouse.io/embed/job_board?for=acme",
                {"url": "https://api.smartrecruiters.com/v1/companies/acme/postings"},
            ],
        )
        self.assertEqual(result.status, "AMBIGUOUS")
        self.assertIsNone(result.provider)
        self.assertEqual(
            {candidate.provider for candidate in result.candidates},
            {"greenhouse", "smartrecruiters"},
        )
        for candidate in result.candidates:
            self.assertIn("NETWORK_ENDPOINT", candidate.evidence)
        self.assertFalse(result.application_supported)

        single = detect_ats(
            GENERIC,
            "",
            observed_endpoints=iter(["https://acme.bamboohr.com/careers/list.php"]),
        )
        self.assertEqual(single.status, "MATCH")
        self.assertEqual(single.provider, "bamboohr")
        self.assertEqual(single.evidence, ("NETWORK_ENDPOINT",))

    def test_network_endpoint_scope_binding_refuses_underspecified_or_spoofed(self):
        for endpoint in (
            "/api/jobs",  # relative, no bound origin
            "api.example.com/jobs",  # schemeless
            "javascript://boards.greenhouse.io/acme",
            "file://boards.greenhouse.io/acme",
            "https://user:password@boards.greenhouse.io/acme",
            "https://boards.greenhouse.io.attacker.example/acme",
            "https://attacker.example/boards.greenhouse.io/acme",
            "https://boards.greenhouse.io:invalid/acme",
            "https://boards.greenhouse.io:65536/acme",
            "https://[invalid/acme",
            "",
            None,
            42,
        ):
            with self.subTest(endpoint=endpoint):
                result = detect_ats(GENERIC, "", observed_endpoints=[endpoint])
                self.assertEqual(result.status, "NO_MATCH")
                self.assertEqual(result.candidates, ())

    def test_same_origin_and_unknown_network_endpoints_are_not_provider_evidence(self):
        for html in (
            '<link rel="preconnect" href="https://careers.acme.example">',
            '<link rel="preconnect" href="/same-origin">',
            '<link rel="preconnect" href="https://unknown-vendor.example/jobs">',
            '<link rel="stylesheet" href="https://boards.greenhouse.io/acme.css">',
            '<iframe src="https://unknown-vendor.example/embed"></iframe>',
            '<link rel="preconnect">',
        ):
            with self.subTest(html=html):
                result = detect_ats(GENERIC, html)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertNotIn("NETWORK_ENDPOINT", result.evidence)
        for endpoint in (
            "https://careers.acme.example/api/jobs",
            "https://unknown-vendor.example/jobs",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    detect_ats(GENERIC, "", observed_endpoints=[endpoint]).status,
                    "NO_MATCH",
                )

    def test_conflicting_network_endpoints_require_explicit_review(self):
        result = detect_ats(
            GENERIC,
            '<link rel="preconnect" href="https://boards.greenhouse.io">'
            '<link rel="preconnect" href="https://jobs.lever.co">',
        )
        self.assertEqual(result.status, "AMBIGUOUS")
        self.assertIsNone(result.provider)
        self.assertEqual(
            {candidate.provider for candidate in result.candidates},
            {"greenhouse", "lever"},
        )
        self.assertFalse(result.application_supported)

    def test_detection_is_deterministic_with_stable_precedence_and_ordering(self):
        calls = []
        for _ in range(3):
            calls.append(detect_ats(
                GENERIC,
                '<link rel="preconnect" href="https://boards.greenhouse.io">'
                '<script src="https://grnh.se/acme.js"></script>'
                '<div id="grnhse_app"></div>',
            ))
        first = calls[0]
        for result in calls[1:]:
            self.assertEqual(result, first)
        self.assertEqual(first.status, "MATCH")
        self.assertEqual(first.provider, "greenhouse")
        self.assertEqual(
            first.evidence,
            ("HTML_SIGNATURE", "NETWORK_ENDPOINT", "SCRIPT_URL"),
        )
        self.assertGreater(first.confidence, 0.72)

    def test_normal_discovery_consumer_connects_the_network_endpoint_signal(self):
        # The production flywheel already calls detect_ats(url, html, redirect_chain)
        # from its career-page corroboration boundary; this proves the new signal is
        # reachable there without a manual helper-ingestion path.
        from services.company_discovery.flywheel import _career_page_is_corroborated

        positive = SimpleNamespace(
            url=GENERIC,
            text='<link rel="preconnect" href="https://boards.greenhouse.io">',
            headers={"content-type": "text/html"},
            history=(),
        )
        negative = SimpleNamespace(
            url=GENERIC,
            text="<main>Careers at Acme. Read about our culture.</main>",
            headers={"content-type": "text/html"},
            history=(),
        )
        self.assertTrue(_career_page_is_corroborated(
            positive, None, homepage_url="https://acme.example"))
        self.assertFalse(_career_page_is_corroborated(
            negative, None, homepage_url="https://acme.example"))


if __name__ == "__main__":
    unittest.main()
