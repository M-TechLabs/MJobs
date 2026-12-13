"""Synthetic declaration coverage for Greenhouse and Lever ATS detection."""

import unittest

from services.ats_detection.detector import detect_ats
from services.ats_detection.providers.greenhouse import GREENHOUSE_ADAPTER
from services.ats_detection.providers.lever import LEVER_ADAPTER


class GreenhouseLeverDetectionDeclarationTests(unittest.TestCase):
    def test_declarations_are_independent_and_preserve_provider_signatures(self):
        self.assertEqual(GREENHOUSE_ADAPTER.provider_id, "greenhouse")
        self.assertEqual(GREENHOUSE_ADAPTER.host_suffixes, ("greenhouse.io", "grnh.se"))
        self.assertIn(("SCRIPT_URL", r"(?:boards|job-boards)\.greenhouse\.io/embed|grnh\.se"),
                      GREENHOUSE_ADAPTER.url_patterns)
        self.assertIn("grnhse_app", GREENHOUSE_ADAPTER.html_signature_tokens)
        self.assertIn("greenhouse", GREENHOUSE_ADAPTER.configuration_aliases)
        self.assertIn("HTML_SIGNATURE", GREENHOUSE_ADAPTER.detection_evidence)

        self.assertEqual(LEVER_ADAPTER.provider_id, "lever")
        self.assertEqual(LEVER_ADAPTER.host_suffixes, ("lever.co",))
        self.assertIn(("PUBLIC_API", r"api\.lever\.co/v0/postings"),
                      LEVER_ADAPTER.url_patterns)
        self.assertIn("lever-jobs-container", LEVER_ADAPTER.html_signature_tokens)
        self.assertIn("leverco", LEVER_ADAPTER.configuration_aliases)
        self.assertIn("HTML_SIGNATURE", LEVER_ADAPTER.detection_evidence)
        self.assertFalse(GREENHOUSE_ADAPTER.application_capabilities)
        self.assertFalse(LEVER_ADAPTER.application_capabilities)

    def test_greenhouse_positive_structural_signals(self):
        cases = (
            ("https://boards.greenhouse.io/acme", "", "HOSTNAME"),
            ("https://careers.acme.example/jobs",
             '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>',
             "SCRIPT_URL"),
            ("https://careers.acme.example/jobs",
             '<div id="grnhse_app"></div>', "HTML_SIGNATURE"),
            ("https://careers.acme.example/jobs",
             '<div data-ats-provider="Greenhouse"></div>', "EMBEDDED_CONFIGURATION"),
        )
        for url, html, evidence in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "greenhouse")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)

    def test_lever_positive_structural_signals(self):
        cases = (
            ("https://jobs.lever.co/acme", "", "HOSTNAME"),
            ("https://careers.acme.example/jobs",
             '<script src="https://api.lever.co/v0/postings/acme"></script>', "PUBLIC_API"),
            ("https://careers.acme.example/jobs",
             '<div id="lever-jobs-container"></div>', "HTML_SIGNATURE"),
            ("https://careers.acme.example/jobs",
             '<script type="application/ld+json">{"atsProvider":"Lever"}</script>',
             "STRUCTURED_METADATA"),
        )
        for url, html, evidence in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "lever")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)

    def test_weak_and_lookalike_signals_fail_closed(self):
        cases = (
            ("https://careers.acme.example/recruiting/",
             '<form action="/recruiting/"></form>'),
            ("https://careers.acme.example/jobs",
             "<main>Greenhouse and Lever hiring pages</main>"),
            ("https://careers.acme.example/jobs",
             '<script src="https://attacker.example/jobs.lever.co/widget.js"></script>'),
            ("https://greenhouse.io.attacker.example/acme", ""),
            ("https://jobs.lever.co.attacker.example/acme", ""),
        )
        for url, html in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertIsNone(result.provider)
                self.assertEqual(result.confidence, 0.0)
                self.assertEqual(result.evidence, ())

    def test_cross_provider_ambiguous_signals_require_review(self):
        result = detect_ats(
            "https://jobs.lever.co/acme",
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>',
        )
        self.assertEqual(result.status, "AMBIGUOUS")
        self.assertIsNone(result.provider)
        self.assertEqual({candidate.provider for candidate in result.candidates},
                         {"greenhouse", "lever"})
        self.assertEqual(result.evidence, ())
        self.assertFalse(result.application_supported)


if __name__ == "__main__":
    unittest.main()
