"""Synthetic declaration coverage for Ashby, SmartRecruiters, and Workable ATS detection."""

from dataclasses import FrozenInstanceError, fields
import unittest

from services.ats_detection.detector import detect_ats
from services.ats_detection.providers.ashby import ASHBY_ADAPTER
from services.ats_detection.providers.declaration import ProviderDetectionAdapter
from services.ats_detection.providers.smartrecruiters import SMARTRECRUITERS_ADAPTER
from services.ats_detection.providers.workable import WORKABLE_ADAPTER


class AtsDetectionProviderDeclarationsD03D05Tests(unittest.TestCase):
    def test_shared_declaration_model_is_frozen_with_expected_fields(self):
        self.assertEqual(
            tuple(field.name for field in fields(ProviderDetectionAdapter)),
            (
                "provider_id",
                "host_suffixes",
                "url_patterns",
                "html_signature_tokens",
                "configuration_aliases",
                "detection_evidence",
                "application_capabilities",
            ),
        )
        for adapter in (ASHBY_ADAPTER, SMARTRECRUITERS_ADAPTER, WORKABLE_ADAPTER):
            self.assertIsInstance(adapter, ProviderDetectionAdapter)
            with self.assertRaises(FrozenInstanceError):
                adapter.provider_id = "mutated"  # type: ignore[misc]

    def test_declarations_are_independent_and_preserve_provider_signatures(self):
        self.assertEqual(ASHBY_ADAPTER.provider_id, "ashby")
        self.assertEqual(ASHBY_ADAPTER.host_suffixes, ("ashbyhq.com",))
        self.assertEqual(
            ASHBY_ADAPTER.url_patterns,
            (("SCRIPT_URL", r"jobs\.ashbyhq\.com|ashbyhq\.com"),),
        )
        self.assertEqual(ASHBY_ADAPTER.html_signature_tokens, frozenset({"ashby-job-board"}))
        self.assertEqual(ASHBY_ADAPTER.configuration_aliases, frozenset({"ashby", "ashbyhq"}))
        self.assertIn("HTML_SIGNATURE", ASHBY_ADAPTER.detection_evidence)
        self.assertFalse(ASHBY_ADAPTER.application_capabilities)

        self.assertEqual(SMARTRECRUITERS_ADAPTER.provider_id, "smartrecruiters")
        self.assertEqual(SMARTRECRUITERS_ADAPTER.host_suffixes, ("smartrecruiters.com",))
        self.assertEqual(
            SMARTRECRUITERS_ADAPTER.url_patterns,
            (("PUBLIC_API", r"api\.smartrecruiters\.com"),),
        )
        self.assertEqual(
            SMARTRECRUITERS_ADAPTER.html_signature_tokens,
            frozenset({"smartrecruiters-jobs"}),
        )
        self.assertEqual(
            SMARTRECRUITERS_ADAPTER.configuration_aliases,
            frozenset({"smartrecruiters"}),
        )
        self.assertIn("PUBLIC_API", SMARTRECRUITERS_ADAPTER.detection_evidence)
        self.assertFalse(SMARTRECRUITERS_ADAPTER.application_capabilities)

        self.assertEqual(WORKABLE_ADAPTER.provider_id, "workable")
        self.assertEqual(WORKABLE_ADAPTER.host_suffixes, ("workable.com",))
        self.assertEqual(
            WORKABLE_ADAPTER.url_patterns,
            (
                ("SCRIPT_URL", r"(?:apply|jobs)\.workable\.com"),
                ("PUBLIC_API", r"workable\.com/api/(?:jobs|widget)"),
            ),
        )
        self.assertEqual(WORKABLE_ADAPTER.html_signature_tokens, frozenset({"workable-jobs"}))
        self.assertEqual(WORKABLE_ADAPTER.configuration_aliases, frozenset({"workable"}))
        self.assertIn("PUBLIC_API", WORKABLE_ADAPTER.detection_evidence)
        self.assertFalse(WORKABLE_ADAPTER.application_capabilities)

    def test_ashby_positive_structural_signals(self):
        cases = (
            ("https://jobs.ashbyhq.com/acme", "", "HOSTNAME"),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://jobs.ashbyhq.com/acme/embed.js"></script>',
                "SCRIPT_URL",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div id="ashby-job-board"></div>',
                "HTML_SIGNATURE",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div data-ats-provider="AshbyHQ"></div>',
                "EMBEDDED_CONFIGURATION",
            ),
            (
                "https://careers.acme.example/jobs",
                '<script type="application/ld+json">{"atsProvider":"Ashby"}</script>',
                "STRUCTURED_METADATA",
            ),
        )
        for url, html, evidence in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "ashby")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)

    def test_smartrecruiters_positive_structural_signals(self):
        cases = (
            ("https://jobs.smartrecruiters.com/Acme", "", "HOSTNAME"),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://api.smartrecruiters.com/v1/companies/Acme/postings"></script>',
                "PUBLIC_API",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div class="smartrecruiters-jobs"></div>',
                "HTML_SIGNATURE",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div data-career-provider="SmartRecruiters"></div>',
                "EMBEDDED_CONFIGURATION",
            ),
            (
                "https://careers.acme.example/jobs",
                '<script type="application/ld+json">{"boardProvider":"SmartRecruiters"}</script>',
                "STRUCTURED_METADATA",
            ),
        )
        for url, html, evidence in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "smartrecruiters")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)

    def test_workable_positive_structural_signals(self):
        cases = (
            ("https://apply.workable.com/acme/", "", "HOSTNAME"),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://jobs.workable.com/widget/acme.js"></script>',
                "SCRIPT_URL",
            ),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://www.workable.com/api/widget/acme"></script>',
                "PUBLIC_API",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div id="workable-jobs"></div>',
                "HTML_SIGNATURE",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div data-ats="Workable"></div>',
                "EMBEDDED_CONFIGURATION",
            ),
        )
        for url, html, evidence in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "workable")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)

    def test_weak_and_ordinary_unrelated_signals_fail_closed(self):
        cases = (
            ("https://careers.acme.example/jobs", "<main>Ashby, SmartRecruiters, and Workable careers</main>"),
            ("https://careers.acme.example/jobs", '<div class="careers-list">Open roles</div>'),
            ("https://careers.acme.example/jobs", '<script src="https://attacker.example/jobs.ashbyhq.com/embed.js"></script>'),
            ("https://ashbyhq.com.attacker.example/acme", ""),
            ("https://smartrecruiters.com.attacker.example/acme", ""),
            ("https://workable.com.attacker.example/acme", ""),
        )
        for url, html in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertIsNone(result.provider)
                self.assertEqual(result.confidence, 0.0)
                self.assertEqual(result.evidence, ())

    def test_cross_provider_ambiguous_signals_require_review(self):
        cases = (
            (
                "https://jobs.ashbyhq.com/acme",
                '<script src="https://api.smartrecruiters.com/v1/companies/Acme/postings"></script>',
                {"ashby", "smartrecruiters"},
            ),
            (
                "https://apply.workable.com/acme/",
                '<div id="ashby-job-board"></div>',
                {"workable", "ashby"},
            ),
        )
        for url, html, expected_providers in cases:
            with self.subTest(url=url, expected_providers=expected_providers):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "AMBIGUOUS")
                self.assertIsNone(result.provider)
                self.assertEqual(
                    {candidate.provider for candidate in result.candidates},
                    expected_providers,
                )
                self.assertEqual(result.evidence, ())
                self.assertFalse(result.application_supported)


if __name__ == "__main__":
    unittest.main()
