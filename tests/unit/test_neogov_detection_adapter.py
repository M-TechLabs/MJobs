"""Contract tests for the independently declared NEOGOV detection adapter."""

from importlib import import_module
from importlib.util import find_spec
import unittest

from services.ats_detection.detector import detect_ats


class NeogovDetectionAdapterTests(unittest.TestCase):
    def test_neogov_adapter_declares_and_enforces_detection_only_capabilities(self):
        try:
            adapter_spec = find_spec("services.ats_detection.providers.neogov")
        except ModuleNotFoundError:
            adapter_spec = None
        if adapter_spec is None:
            self.fail("NEOGOV detection must have an independently traceable provider adapter")

        adapter = import_module("services.ats_detection.providers.neogov").NEOGOV_ADAPTER
        self.assertEqual(adapter.provider_id, "neogov")
        self.assertEqual(
            adapter.detection_evidence,
            frozenset({
                "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
                "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
                "HTML_SIGNATURE", "NETWORK_ENDPOINT",
            }),
        )
        self.assertEqual(
            adapter.html_signature_tokens,
            frozenset({"neogov-careers", "governmentjobs-careers"}),
        )
        self.assertEqual(adapter.application_capabilities, frozenset())

        fixtures = (
            ("https://jobs.governmentjobs.com/careers/city", "", (), "HOSTNAME"),
            ("https://city.example/careers", "", ("https://portal.neogov.com/city",),
             "REDIRECT_HOSTNAME"),
            ("https://city.example/careerpages/jobs",
             '<div data-ats-provider="GovernmentJobs"></div>', (),
             "EMBEDDED_CONFIGURATION"),
            ("https://city.example/careers",
             '<script src="https://careers.neogov.com/widget.js"></script>', (),
             "SCRIPT_URL"),
            ("https://city.example/careers",
             '<form action="https://jobs.governmentjobs.com/city/apply"></form>', (),
             "FORM_ACTION"),
            ("https://city.example/careers",
             '<script type="application/ld+json">'
             '{"@type":"Organization","atsProvider":"NEOGOV"}</script>', (),
             "STRUCTURED_METADATA"),
        )
        for url, html, redirects, evidence in fixtures:
            with self.subTest(url=url, evidence=evidence):
                result = detect_ats(url, html, redirect_chain=redirects)
                self.assertEqual(result.status, "MATCH")
                self.assertEqual(result.provider, "neogov")
                self.assertIn(evidence, result.evidence)
                if evidence == "EMBEDDED_CONFIGURATION":
                    self.assertIn("URL_STRUCTURE", result.evidence)
                self.assertFalse(result.application_supported)

        weak_path = detect_ats("https://city.example/careerpages/jobs")
        self.assertEqual(weak_path.status, "NO_MATCH")
        self.assertFalse(weak_path.application_supported)

        deceptive_host = detect_ats("https://governmentjobs.com.attacker.example/careers")
        self.assertEqual(deceptive_host.status, "NO_MATCH")
        self.assertFalse(deceptive_host.application_supported)


if __name__ == "__main__":
    unittest.main()
