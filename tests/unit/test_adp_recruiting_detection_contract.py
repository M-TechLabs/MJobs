"""Synthetic, detection-only contract for ADP Recruiting signals."""

import unittest

from services.ats_detection.detector import detect_ats
from services.ats_detection.providers.adp_recruiting import ADP_RECRUITING_ADAPTER


class AdpRecruitingDetectionContractTests(unittest.TestCase):
    def test_supported_public_host_and_explicit_metadata_signals(self):
        cases = (
            ("https://jobs.adp.com/acme/careers/job/123", "", None, "HOSTNAME"),
            (
                "https://careers.acme.example/jobs",
                "",
                ["https://recruiting.adp.com/acme/careers/detail/123"],
                "REDIRECT_HOSTNAME",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div data-ats-provider="adprecruiting"></div>',
                None,
                "EMBEDDED_CONFIGURATION",
            ),
            (
                "https://careers.acme.example/jobs",
                '<script type="application/ld+json">{"atsProvider":"adp"}</script>',
                None,
                "STRUCTURED_METADATA",
            ),
        )
        for url, html, redirects, evidence in cases:
            with self.subTest(evidence=evidence):
                result = detect_ats(url, html, redirect_chain=redirects or ())
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "adp_recruiting")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)

    def test_unrelated_hostname_and_metadata_do_not_claim_adp(self):
        cases = (
            ("https://jobs.adp.com.attacker.example/careers/job/123", ""),
            (
                "https://careers.acme.example/jobs",
                '<script type="application/ld+json">{"atsProvider":"not-adp"}</script>',
            ),
            (
                "https://careers.acme.example/jobs",
                '<main>ADP Recruiting</main>',
            ),
        )
        for url, html in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertIsNone(result.provider)
                self.assertEqual(result.evidence, ())
                self.assertFalse(result.application_supported)

    def test_adapter_does_not_declare_application_capabilities(self):
        self.assertEqual(ADP_RECRUITING_ADAPTER.provider_id, "adp_recruiting")
        self.assertEqual(ADP_RECRUITING_ADAPTER.application_capabilities, frozenset())


if __name__ == "__main__":
    unittest.main()
