"""Executable checklist for the MJ-REQ-295 final implementation report."""
from pathlib import Path
import re
import unittest

from services.applications.provider_registry import DEFAULT_APPLICATION_ADAPTER_REGISTRY
from services.ats_detection.detector import KNOWN_ATS_PROVIDERS
from services.company_discovery.ats_provider_contracts import PUBLIC_ATS_PROVIDER_REGISTRY
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY


ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs" / "IMPLEMENTATION_REPORT.md"
SPEC = ROOT / "docs" / "spec" / "source" / "MJobs_Startup_Prompt.original.md"

SOURCE_NAMES = {
    "lever": "Lever",
    "greenhouse": "Greenhouse",
    "recruitee": "Recruitee",
    "workable": "Workable",
    "smartrecruiters": "SmartRecruiters",
    "testedrecruits": "TestedRecruits",
    "remotive": "Remotive",
    "wwr": "We Work Remotely",
    "yubhub": "YubHub",
    "remoteok": "RemoteOK",
    "arbeitnow": "Arbeitnow",
    "usajobs": "USAJOBS",
    "remoterocketship": "Remote Rocketship",
    "browser": "Browser",
    "accessibility": "Accessibility",
}

APPLICATION_NAMES = {
    "ashby": "Ashby",
    "bamboohr": "BambooHR",
    "breezy": "Breezy",
    "dayforce": "Dayforce",
    "generic_html": "Generic HTML",
    "greenhouse": "Greenhouse",
    "icims": "iCIMS",
    "jobvite": "Jobvite",
    "lever": "Lever",
    "oracle_taleo": "Oracle Taleo",
    "recruitee": "Recruitee",
    "smartrecruiters": "SmartRecruiters",
    "successfactors": "SuccessFactors",
    "teamtailor": "Teamtailor",
    "workable": "Workable",
    "workday": "Workday",
}

DETECTOR_NAMES = {
    "adp_recruiting": "ADP Recruiting",
    "applicantpro": "ApplicantPro",
    "ashby": "Ashby",
    "bamboohr": "BambooHR",
    "breezy": "Breezy",
    "dayforce": "Dayforce",
    "greenhouse": "Greenhouse",
    "icims": "iCIMS",
    "jazzhr": "JazzHR",
    "jobvite": "Jobvite",
    "lever": "Lever",
    "neogov": "NeoGov",
    "oracle_taleo": "Oracle Taleo",
    "paycom": "Paycom",
    "paylocity": "Paylocity",
    "recruitee": "Recruitee",
    "smartrecruiters": "SmartRecruiters",
    "successfactors": "SuccessFactors",
    "teamtailor": "Teamtailor",
    "ukg": "UKG",
    "workable": "Workable",
    "workday": "Workday",
}

ENROLLMENT_NAMES = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "recruitee": "Recruitee",
    "smartrecruiters": "SmartRecruiters",
    "workable": "Workable",
}


def report_text() -> str:
    return REPORT.read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    match = re.search(
        rf"^## {re.escape(heading)}\s*\n(.*?)(?=^## |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if match is None:
        raise AssertionError(f"Missing required report section: {heading}")
    return match.group(1)


class ImplementationReport295Tests(unittest.TestCase):
    def test_all_fourteen_required_sections_match_the_authority_in_order(self):
        specification = SPEC.read_text(encoding="utf-8")
        authority = re.search(
            r"^# 295\. .*?(?=^# 296\. )", specification, re.MULTILINE | re.DOTALL
        )
        self.assertIsNotNone(authority)
        required = re.findall(r"^## (.+?)\s*$", authority.group(0), re.MULTILINE)
        actual = re.findall(r"^## (.+?)\s*$", report_text(), re.MULTILINE)
        self.assertEqual(len(required), 14)
        self.assertEqual(actual, required)

    def test_sections_cover_the_required_services_sources_documents_and_modes(self):
        text = report_text()
        services = section(text, "Services").casefold()
        for item in ("frontend", "backend", "database", "redis", "scheduler",
                     "workers", "browser automation"):
            with self.subTest(section="Services", item=item):
                self.assertIn(item, services)

        documents = section(text, "Documents").casefold()
        for item in ("resume parsing", "resume tailoring", "factual validation",
                     "cover letters", "formats"):
            with self.subTest(section="Documents", item=item):
                self.assertIn(item, documents)

        matching = section(text, "Matching").casefold()
        self.assertIn("deterministic", matching)
        self.assertIn("ai", matching)

        deduplication = section(text, "Deduplication").casefold()
        for item in ("strong", "similarity", "threshold", "application-route"):
            with self.subTest(section="Deduplication", item=item):
                self.assertIn(item, deduplication)

    def test_tests_external_limitations_and_deployment_are_explicit(self):
        text = report_text()
        tests = section(text, "Tests").casefold()
        for item in ("python -m pytest", "pass", "fail", "not run"):
            with self.subTest(section="Tests", item=item):
                self.assertIn(item, tests)

        external = section(text, "External Limitations").casefold()
        for item in ("captcha", "account", "source", "markup", "mandatory question"):
            with self.subTest(section="External Limitations", item=item):
                self.assertIn(item, external)

        deployment = section(text, "Deployment").casefold()
        for item in ("git clone", "start-mjobs.ps1", "127.0.0.1:18700",
                     "127.0.0.1:18701"):
            with self.subTest(section="Deployment", item=item):
                self.assertIn(item, deployment)

        self.assertGreater(len(section(text, "Known Limitations").strip()), 200)
        improvements = section(text, "Next Recommended Improvements")
        self.assertGreaterEqual(len(re.findall(r"^\d+\.\s", improvements, re.MULTILINE)), 3)

    def test_sources_cover_every_current_default_source_provider(self):
        registered = set(DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
        self.assertEqual(registered, set(SOURCE_NAMES))
        sources = section(report_text(), "Sources")
        self.assertIn("strategy", sources.casefold())
        self.assertIn("working status", sources.casefold())
        self.assertIn("limitations", sources.casefold())
        for provider, display_name in SOURCE_NAMES.items():
            with self.subTest(provider=provider):
                self.assertRegex(sources, rf"(?m)^\| {re.escape(display_name)}(?: \([^)]*\))? \|")

    def test_applications_cover_every_current_application_adapter_with_boundaries(self):
        registered = set(DEFAULT_APPLICATION_ADAPTER_REGISTRY.providers())
        self.assertEqual(registered, set(APPLICATION_NAMES))
        applications = section(report_text(), "Applications")
        for header in ("public autofill", "public upload", "public submit",
                       "public confirmation", "question handling", "limitations"):
            with self.subTest(header=header):
                self.assertIn(header, applications.casefold())
        for provider, display_name in APPLICATION_NAMES.items():
            with self.subTest(provider=provider):
                rows = re.findall(
                    rf"(?m)^\| {re.escape(display_name)} \|", applications
                )
                self.assertEqual(len(rows), 2)

    def test_company_discovery_matches_current_detector_and_enrollment_registries(self):
        discovery = section(report_text(), "Company Discovery")
        self.assertIn("domain resolution", discovery.casefold())
        self.assertIn("career discovery", discovery.casefold())
        self.assertIn("ats detectors", discovery.casefold())
        self.assertIn("company source enrollment", discovery.casefold())
        self.assertIn("tested providers", discovery.casefold())
        self.assertIn("twenty-two", discovery.casefold())

        detectors = set(KNOWN_ATS_PROVIDERS)
        self.assertEqual(detectors, set(DETECTOR_NAMES))
        for provider, display_name in DETECTOR_NAMES.items():
            with self.subTest(detector=provider):
                self.assertRegex(discovery, rf"\b{re.escape(display_name)}\b")

        enrolled = set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts)
        self.assertEqual(enrolled, set(ENROLLMENT_NAMES))
        enrollment_row = next(
            line for line in discovery.splitlines()
            if line.startswith("| Company source enrollment |")
        )
        for provider, display_name in ENROLLMENT_NAMES.items():
            with self.subTest(enrolled=provider):
                self.assertIn(display_name, enrollment_row)

    def test_report_keeps_truthful_partial_boundary_and_no_issue_closure_claim(self):
        text = report_text()
        folded = text.casefold()
        self.assertIn("mj-req-295", folded)
        self.assertIn("294", folded)
        self.assertIn("developer-preview", folded)
        self.assertIn("does not accept", folded)
        self.assertIn("cannot accept", folded)
        self.assertIn("partial", folded)
        self.assertIn("external submission", folded)
        self.assertIn("remain off", folded)
        self.assertNotIn("five implemented collectors", folded)
        self.assertNotIn("eleven built-in adapters", folded)
        self.assertIsNone(re.search(
            r"\b(?:close[sd]?|closing|fix(?:e[sd])?|fixing|"
            r"resolve[sd]?|resolving)\s+(?:#|issues/)?295\b",
            text,
            re.IGNORECASE,
        ))


if __name__ == "__main__":
    unittest.main()
