"""Synthetic declarations for iCIMS, Oracle Taleo, SuccessFactors, Dayforce, ADP Recruiting, JazzHR, ApplicantPro, UKG, Paycom and Paylocity."""

from dataclasses import FrozenInstanceError, fields
import unittest

from services.ats_detection.detector import detect_ats
from services.ats_detection.providers.adp_recruiting import ADP_RECRUITING_ADAPTER
from services.ats_detection.providers.applicantpro import APPLICANTPRO_ADAPTER
from services.ats_detection.providers.dayforce import DAYFORCE_ADAPTER
from services.ats_detection.providers.declaration import ProviderDetectionAdapter
from services.ats_detection.providers.icims import ICIMS_ADAPTER
from services.ats_detection.providers.jazzhr import JAZZHR_ADAPTER
from services.ats_detection.providers.oracle_taleo import ORACLE_TALEO_ADAPTER
from services.ats_detection.providers.paycom import PAYCOM_ADAPTER
from services.ats_detection.providers.paylocity import PAYLOCITY_ADAPTER
from services.ats_detection.providers.successfactors import SUCCESSFACTORS_ADAPTER
from services.ats_detection.providers.ukg import UKG_ADAPTER


ADAPTERS = (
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
)


class AtsDetectionProviderDeclarationsD12D21Tests(unittest.TestCase):
    def test_declarations_use_frozen_shared_model_and_preserve_signatures(self):
        self.assertEqual(
            tuple(field.name for field in fields(ProviderDetectionAdapter)),
            (
                "provider_id", "host_suffixes", "url_patterns", "html_signature_tokens",
                "configuration_aliases", "detection_evidence", "application_capabilities",
            ),
        )
        expected = (
            ("icims", ("icims.com",),
             (("URL_STRUCTURE", r"/jobs/\d+/(?:job|.*?jobid=)|[?&]jobid=\d+"),
              ("SCRIPT_URL", r"(?:static|careers-[a-z0-9-]+)\.icims\.com")),
             {"icims"}),
            ("oracle_taleo", ("taleo.net",),
             (("URL_STRUCTURE", r"/careersection/|/careersection\.ftl"),),
             {"taleo", "oracletaleo"}),
            ("successfactors", ("successfactors.com", "successfactors.eu", "successfactors.de"),
             (("URL_STRUCTURE", r"/career\?company=|/careersection/"),),
             {"successfactors"}),
            ("dayforce", ("dayforcehcm.com", "dayforce.com"),
             (("URL_STRUCTURE", r"/mydayforce/"),),
             {"dayforce"}),
            ("adp_recruiting", ("jobs.adp.com", "recruiting.adp.com", "workforcenow.adp.com",
                               "myjobs.adp.com", "myjobs.cf.adp.com"),
             (("URL_STRUCTURE",
               r"/careers/(?:detail|job)/|/en/jobs/\d+|/mascsr/default/mdf/recruitment/recruitment\.html"),),
             {"adp", "adprecruiting", "adprecruitingmanagement", "adpworkforcenow", "workforcenow"}),
            ("jazzhr", ("jazz.co", "jazzhr.com", "applytojob.com"),
             (("URL_STRUCTURE", r"/careers/[^/]+/jobs/"),),
             {"jazzhr", "jazz"}),
            ("applicantpro", ("applicantpro.com",), (), {"applicantpro"}),
            ("ukg", ("ultipro.com", "jobs.ukg.com"),
             (("URL_STRUCTURE", r"/careers/job/|/careers/jobs/"),),
             {"ukg", "ultipro"}),
            ("paycom", ("paycomonline.net",),
             (("URL_STRUCTURE", r"/v4/ats/web.php/jobs/"),),
             {"paycom"}),
            ("paylocity", ("paylocity.com",),
             (("URL_STRUCTURE", r"/recruiting/"),),
             {"paylocity"}),
        )
        expected_html = {
            "icims": {"icims-careers", "icims-job-board"},
            "oracle_taleo": {"taleo-careers", "taleo-job-board"},
            "successfactors": {"successfactors-careers", "successfactors-job-board"},
            "dayforce": {"dayforce-careers", "dayforce-job-board"},
            "adp_recruiting": {"adp-recruiting-careers", "adp-job-board"},
            "jazzhr": {"jazzhr-careers", "jazzhr-job-board"},
            "applicantpro": {"applicantpro-careers", "applicantpro-job-board"},
            "ukg": {"ukg-careers", "ultipro-job-board"},
            "paycom": {"paycom-careers", "paycom-job-board"},
            "paylocity": {"paylocity-careers", "paylocity-job-board"},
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
                self.assertTrue({"HOSTNAME", "REDIRECT_HOSTNAME", "SCRIPT_URL", "FORM_ACTION",
                                 "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA"}
                                <= adapter.detection_evidence)
                with self.assertRaises(FrozenInstanceError):
                    adapter.provider_id = "mutated"  # type: ignore[misc]

    def test_supported_hosts_redirects_and_configuration_aliases_match_detection_only(self):
        urls = {
            "icims": "https://careers-acme.icims.com/jobs/1234/job",
            "oracle_taleo": "https://acme.taleo.net/careersection/ext/jobsearch.ftl",
            "successfactors": "https://career4.successfactors.com/career?company=Acme",
            "dayforce": "https://us.dayforcehcm.com/CandidatePortal/en-US/acme",
            "adp_recruiting": "https://jobs.adp.com/careers/job/123",
            "jazzhr": "https://acme.applytojob.jazz.co/apply",
            "applicantpro": "https://acme.applicantpro.com/jobs/",
            "ukg": "https://recruiting2.ultipro.com/ACM/JobBoard/123",
            "paycom": "https://www.paycomonline.net/v4/ats/web.php/jobs/123",
            "paylocity": "https://recruiting.paylocity.com/recruiting/jobs/All/acme",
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
            first_alias = sorted(adapter.configuration_aliases)[0]
            with self.subTest(provider=provider, evidence="metadata", alias=first_alias):
                result = detect_ats(
                    generic,
                    f'<script type="application/ld+json">{{"atsProvider":"{first_alias}"}}</script>',
                )
                self.assert_match(result, provider, "STRUCTURED_METADATA")

        icims_script = detect_ats(
            generic,
            '<script src="https://static.icims.com/widget/jobs.js"></script>',
        )
        self.assert_match(icims_script, "icims", "SCRIPT_URL")

        jazzhr_hosted = detect_ats("https://careerpagejazzhr3.applytojob.com/apply/")
        self.assert_match(jazzhr_hosted, "jazzhr", "HOSTNAME")

    def test_weak_path_only_and_untrusted_signals_fail_closed(self):
        weak_paths = (
            "https://careers.acme.example/jobs/1234/job",
            "https://careers.acme.example/careersection/ext",
            "https://careers.acme.example/career?company=Acme",
            "https://careers.acme.example/mydayforce/",
            "https://careers.acme.example/careers/detail/123",
            "https://careers.acme.example/careers/acme/jobs/123",
            "https://careers.acme.example/careers/job/123",
            "https://careers.acme.example/en/jobs/123",
            "https://careers.acme.example/mascsr/default/mdf/recruitment/recruitment.html",
            "https://careers.acme.example/v4/ats/web.php/jobs/123",
            "https://careers.acme.example/recruiting/",
            "https://careers.acme.example/apply/",
        )
        for url in weak_paths:
            with self.subTest(url=url):
                result = detect_ats(url)
                self.assertEqual(result.status, "NO_MATCH")
                self.assertIsNone(result.provider)
                self.assertEqual(result.confidence, 0.0)
                self.assertEqual(result.evidence, ())
                self.assertEqual(result.candidates, ())
                self.assertFalse(result.application_supported)

        negatives = (
            ("https://careers.acme.example/jobs",
             "<main>iCIMS Taleo SuccessFactors Dayforce ADP JazzHR ApplicantPro UKG Paycom Paylocity</main>"),
            ("https://icims.com.attacker.example/jobs", ""),
            ("https://taleo.net.attacker.example/careersection/", ""),
            ("https://successfactors.com.attacker.example/career", ""),
            ("https://dayforcehcm.com.attacker.example/mydayforce/", ""),
            ("https://jobs.adp.com.attacker.example/careers/job/1", ""),
            ("https://workforcenow.adp.com.attacker.example/mascsr/default/mdf/recruitment/recruitment.html", ""),
            ("https://myjobs.adp.com.attacker.example/acme", ""),
            ("https://jazzhr.com.attacker.example/careers/acme/jobs/1", ""),
            ("https://applytojob.com.attacker.example/apply/", ""),
            ("https://applicantpro.com.attacker.example/jobs", ""),
            ("https://jobs.ukg.com.attacker.example/careers/job/1", ""),
            ("https://paycomonline.net.attacker.example/v4/ats/web.php/jobs/1", ""),
            ("https://paylocity.com.attacker.example/recruiting/", ""),
            ("https://careers.acme.example/jobs",
             '<script src="https://attacker.example/static.icims.com/widget.js"></script>'),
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
