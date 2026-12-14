"""Synthetic declarations for Workday, Jobvite, BambooHR, Recruitee, Teamtailor and Breezy."""

from dataclasses import FrozenInstanceError, fields
import unittest

from services.ats_detection.detector import detect_ats
from services.ats_detection.providers.bamboohr import BAMBOOHR_ADAPTER
from services.ats_detection.providers.breezy import BREEZY_ADAPTER
from services.ats_detection.providers.declaration import ProviderDetectionAdapter
from services.ats_detection.providers.jobvite import JOBVITE_ADAPTER
from services.ats_detection.providers.recruitee import RECRUITEE_ADAPTER
from services.ats_detection.providers.teamtailor import TEAMTAILOR_ADAPTER
from services.ats_detection.providers.workday import WORKDAY_ADAPTER


ADAPTERS = (
    WORKDAY_ADAPTER,
    JOBVITE_ADAPTER,
    BAMBOOHR_ADAPTER,
    RECRUITEE_ADAPTER,
    TEAMTAILOR_ADAPTER,
    BREEZY_ADAPTER,
)


class AtsDetectionProviderDeclarationsD06D11Tests(unittest.TestCase):
    def test_declarations_use_frozen_shared_model_and_preserve_signatures(self):
        self.assertEqual(
            tuple(field.name for field in fields(ProviderDetectionAdapter)),
            (
                "provider_id", "host_suffixes", "url_patterns", "html_signature_tokens",
                "configuration_aliases", "detection_evidence", "application_capabilities",
            ),
        )
        expected = (
            ("workday", ("myworkdayjobs.com", "workdayjobs.com"),
             (("URL_STRUCTURE", r"/wday/cxs/|/hcmui/candidateexperience|/job/[^/]+/[^/]+_r\d+"),),
             {"workday", "myworkdayjobs"}),
            ("jobvite", ("jobvite.com",), (("SCRIPT_URL", r"jobs\.jobvite\.com"),), {"jobvite"}),
            ("bamboohr", ("bamboohr.com",),
             (("URL_STRUCTURE", r"/careers/list(?:\.php)?|/jobs/view\.php"),), {"bamboohr"}),
            ("recruitee", ("recruitee.com",),
             (("SCRIPT_URL", r"(?:jobs|careers)\.recruitee\.com"),), {"recruitee"}),
            ("teamtailor", ("teamtailor.com",),
             (("SCRIPT_URL", r"(?:career|jobs)\.teamtailor\.com"),), {"teamtailor"}),
            ("breezy", ("breezy.hr",), (("SCRIPT_URL", r"breezy\.hr"),), {"breezy", "breezyhr"}),
        )
        expected_html = {
            "workday": {"workday-candidate-experience", "myworkday-job-board"},
            "jobvite": {"jobvite-careers", "jv-careersite"},
            "bamboohr": {"bamboohr-careers", "bamboohr-job-board"},
            "recruitee": {"recruitee-careers", "recruitee-job-board"},
            "teamtailor": {"teamtailor-careers", "teamtailor-job-board"},
            "breezy": {"breezy-careers", "breezy-job-board"},
        }
        for adapter, (provider, hosts, patterns, aliases) in zip(ADAPTERS, expected):
            with self.subTest(provider=provider):
                self.assertIsInstance(adapter, ProviderDetectionAdapter)
                self.assertEqual(adapter.provider_id, provider)
                self.assertEqual(adapter.host_suffixes, hosts)
                self.assertEqual(adapter.url_patterns, patterns)
                self.assertEqual(adapter.html_signature_tokens,
                                 frozenset(expected_html[provider]))
                self.assertIn("HTML_SIGNATURE", adapter.detection_evidence)
                self.assertIn("NETWORK_ENDPOINT", adapter.detection_evidence)
                self.assertEqual(adapter.configuration_aliases, frozenset(aliases))
                self.assertEqual(adapter.application_capabilities, frozenset())
                self.assertTrue({"HOSTNAME", "REDIRECT_HOSTNAME", "FORM_ACTION",
                                 "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA"}
                                <= adapter.detection_evidence)
                with self.assertRaises(FrozenInstanceError):
                    adapter.provider_id = "mutated"  # type: ignore[misc]

    def test_supported_hosts_redirects_and_configuration_aliases_match_detection_only(self):
        urls = {
            "workday": "https://acme.myworkdayjobs.com/en-US/External",
            "jobvite": "https://jobs.jobvite.com/acme",
            "bamboohr": "https://acme.bamboohr.com/careers/list.php",
            "recruitee": "https://acme.recruitee.com/o/jobs",
            "teamtailor": "https://acme.teamtailor.com/jobs",
            "breezy": "https://acme.breezy.hr/",
        }
        generic = "https://careers.acme.example/jobs"
        for adapter in ADAPTERS:
            provider = adapter.provider_id
            with self.subTest(provider=provider, evidence="hostname"):
                self.assert_match(detect_ats(urls[provider]), provider, "HOSTNAME")
            with self.subTest(provider=provider, evidence="redirect"):
                self.assert_match(
                    detect_ats(generic, redirect_chain=[urls[provider]]),
                    provider, "REDIRECT_HOSTNAME",
                )
            for alias in adapter.configuration_aliases:
                with self.subTest(provider=provider, evidence="configuration", alias=alias):
                    result = detect_ats(generic, f'<div data-ats-provider="{alias}"></div>')
                    self.assert_match(result, provider, "EMBEDDED_CONFIGURATION")

    def test_custom_host_url_shapes_and_untrusted_or_weak_signals_fail_closed(self):
        for url in (
            "https://careers.example/job/US/Engineer_R123",
            "https://careers.example/careers/list.php",
            "https://careers.example/jobs/view.php",
        ):
            with self.subTest(url=url):
                result = detect_ats(url)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertEqual(result.candidates, ())
                self.assertEqual(result.evidence, ())

        negatives = (
            ("https://careers.acme.example/jobs", "<main>Workday Jobvite BambooHR Recruitee Teamtailor Breezy</main>"),
            ("https://jobvite.com.attacker.example/acme", ""),
            ("https://acme.bamboohr.com.attacker.example/jobs", ""),
            ("https://recruitee.com@attacker.example/jobs", ""),
            ("https://jobs.teamtailor.com.attacker.example/jobs", ""),
            ("https://breezy.hr.attacker.example/jobs", ""),
            ("https://careers.acme.example/jobs",
             '<script src="https://attacker.example/jobs.jobvite.com/embed.js"></script>'),
        )
        for url, html in negatives:
            with self.subTest(url=url, html=html):
                result = detect_ats(url, html)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertIsNone(result.provider)
                self.assertEqual(result.confidence, 0.0)
                self.assertEqual(result.evidence, ())
                self.assertEqual(result.candidates, ())
                self.assertFalse(result.application_supported)

    def assert_match(self, result, provider, evidence):
        self.assertEqual(result.status, "MATCH")
        self.assertEqual(result.provider, provider)
        self.assertIn(evidence, result.evidence)
        self.assertEqual(result.candidates[0].provider, provider)
        self.assertEqual(result.evidence, result.candidates[0].evidence)
        self.assertEqual(result.evidence, tuple(sorted(result.evidence)))
        self.assertFalse(result.application_supported)


if __name__ == "__main__":
    unittest.main()
