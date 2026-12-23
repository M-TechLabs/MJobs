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

    def test_public_workforce_now_and_myjobs_hosts_and_embedded_assets_match_detection_only(self):
        workforce_now_url = (
            "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
            "?ccId=19000101_000001&cid=example&lang=en_US"
        )
        direct = detect_ats(
            workforce_now_url,
            '<script src="https://static.workforcenow.adp.com/mas/mdf/26.45.10/mdfCore.js"></script>',
        )
        self.assertEqual(direct.status, "MATCH")
        self.assertEqual(direct.provider, "adp_recruiting")
        self.assertEqual(direct.evidence, ("HOSTNAME", "SCRIPT_URL", "URL_STRUCTURE"))
        self.assertIsNone(direct.tenant)
        self.assertFalse(direct.authoritative_enrollment)
        self.assertFalse(direct.application_supported)
        self.assertEqual(direct.support_status, "UNSUPPORTED")

        cases = (
            (
                "https://careers.acme.example/jobs",
                '<script src="https://static.workforcenow.adp.com/mas/mdf/26.45.10/mdfCore.js"></script>',
                None,
                "SCRIPT_URL",
            ),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://myjobs.cf.adp.com/main.c683dba0e2175a4b.js"></script>',
                None,
                "SCRIPT_URL",
            ),
            (
                "https://careers.acme.example/jobs",
                "",
                ["https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=example"],
                "REDIRECT_HOSTNAME",
            ),
            (
                "https://myjobs.adp.com/acme",
                "",
                None,
                "HOSTNAME",
            ),
            (
                "https://careers.acme.example/jobs",
                '<div data-ats-provider="ADP Workforce Now"></div>',
                None,
                "EMBEDDED_CONFIGURATION",
            ),
            (
                "https://careers.acme.example/jobs",
                '<script type="application/ld+json">{"atsProvider":"WorkforceNow"}</script>',
                None,
                "STRUCTURED_METADATA",
            ),
        )
        for url, html, redirects, evidence in cases:
            with self.subTest(evidence=evidence, url=url):
                result = detect_ats(url, html, redirect_chain=redirects or ())
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "adp_recruiting")
                self.assertIn(evidence, result.evidence)
                self.assertFalse(result.application_supported)
                self.assertFalse(result.authoritative_enrollment)

    def test_workforce_now_lookalikes_and_path_only_evidence_fail_closed(self):
        cases = (
            (
                "https://workforcenow.adp.com.attacker.example/mascsr/default/mdf/recruitment/recruitment.html",
                "",
                (),
            ),
            (
                "https://myjobs.adp.com.attacker.example/acme",
                "",
                (),
            ),
            (
                "https://careers.acme.example/mascsr/default/mdf/recruitment/recruitment.html",
                "",
                (),
            ),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://attacker.example/static.workforcenow.adp.com/mdfCore.js"></script>',
                (),
            ),
            (
                "https://careers.acme.example/jobs",
                '<script src="https://attacker.example/myjobs.cf.adp.com/main.js"></script>',
                (),
            ),
            (
                "https://careers.acme.example/jobs",
                '<div data-ats-provider="not-adp-workforce-now"></div>',
                (),
            ),
        )
        for url, html, redirects in cases:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html, redirect_chain=redirects)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertIsNone(result.provider)
                self.assertEqual(result.evidence, ())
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
