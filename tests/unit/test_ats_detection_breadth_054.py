"""Custom-domain ATS detection breadth for every provider named in spec sections 63-65.

Every page here is a synthetic, recorded-style HTML fixture on a fictional
`.example` careers domain. Detection is exercised through the same
non-fetching `detect_ats` entry point used in production. Detection never
authorizes application support, and lookalike, suffix, userinfo and
javascript endpoints must not identify a provider.
"""
import unittest

from services.ats_detection.detector import KNOWN_ATS_PROVIDERS, detect_ats

CUSTOM_CAREERS_URL = "https://careers.northwind-fixture.example/open-roles"

# provider id -> an exact vendor-hosted endpoint on that provider's real host family.
VENDOR_ENDPOINTS = {
    "greenhouse": "https://boards.greenhouse.io/northwind/jobs/1001/apply",
    "lever": "https://jobs.lever.co/northwind/apply",
    "ashby": "https://jobs.ashbyhq.com/northwind/apply",
    "smartrecruiters": "https://jobs.smartrecruiters.com/northwind/apply",
    "workable": "https://apply.workable.com/northwind/apply",
    "workday": "https://northwind.myworkdayjobs.com/en-US/External/apply",
    "jobvite": "https://jobs.jobvite.com/northwind/apply",
    "bamboohr": "https://northwind.bamboohr.com/careers/apply",
    "recruitee": "https://northwind.recruitee.com/o/apply",
    "teamtailor": "https://northwind.teamtailor.com/jobs/apply",
    "breezy": "https://northwind.breezy.hr/apply",
    "icims": "https://careers-northwind.icims.com/jobs/apply",
    "oracle_taleo": "https://northwind.taleo.net/careersection/apply",
    "successfactors": "https://northwind.successfactors.eu/career/apply",
    "dayforce": "https://northwind.dayforcehcm.com/CandidatePortal/apply",
    "adp_recruiting": "https://jobs.adp.com/northwind/apply",
    "jazzhr": "https://apply.jazz.co/northwind/apply",
    "applicantpro": "https://northwind.applicantpro.com/jobs/apply",
    "ukg": "https://northwind.ultipro.com/careers/apply",
    "paycom": "https://careers.paycomonline.net/northwind/apply",
    "paylocity": "https://careers.paylocity.com/northwind/jobs/apply",
    "neogov": "https://northwind.governmentjobs.com/careers/northwind/apply",
}

# The explicit set of providers the spec lists in section 63.
SPEC_PROVIDERS = frozenset({
    "greenhouse", "lever", "ashby", "smartrecruiters", "workable", "workday", "jobvite",
    "bamboohr", "recruitee", "teamtailor", "breezy", "icims", "oracle_taleo",
    "successfactors", "dayforce", "adp_recruiting", "jazzhr", "applicantpro", "ukg",
    "paycom", "paylocity", "neogov",
})


def _form_page(action: str) -> str:
    return (
        "<html><head><title>Open roles at Northwind Fixture</title></head><body>"
        f'<form action="{action}" method="post"><input name="q"></form>'
        "</body></html>"
    )


def _script_page(src: str) -> str:
    return (
        "<html><body><main>Northwind Fixture careers</main>"
        f'<script src="{src}"></script></body></html>'
    )


class AtsDetectionCustomDomainBreadthTests(unittest.TestCase):
    def test_table_covers_exactly_the_spec_providers_and_registered_detectors(self):
        self.assertEqual(frozenset(VENDOR_ENDPOINTS), SPEC_PROVIDERS)
        self.assertEqual(SPEC_PROVIDERS, KNOWN_ATS_PROVIDERS)

    def test_vendor_form_action_behind_custom_domain_identifies_each_provider(self):
        for provider, endpoint in sorted(VENDOR_ENDPOINTS.items()):
            with self.subTest(provider=provider):
                result = detect_ats(CUSTOM_CAREERS_URL, _form_page(endpoint))
                self.assertEqual(result.status, "MATCH", result)
                self.assertEqual(result.provider, provider)
                self.assertEqual(result.visible_careers_url, CUSTOM_CAREERS_URL)
                self.assertIn("FORM_ACTION", result.evidence)
                self.assertFalse(result.application_supported)
                self.assertFalse(result.authoritative_enrollment)
                self.assertIsNone(result.tenant)

    def test_vendor_script_behind_custom_domain_identifies_each_provider(self):
        for provider, endpoint in sorted(VENDOR_ENDPOINTS.items()):
            with self.subTest(provider=provider):
                src = endpoint.rsplit("/", 1)[0] + "/embed.js"
                result = detect_ats(CUSTOM_CAREERS_URL, _script_page(src))
                self.assertEqual(result.status, "MATCH", result)
                self.assertEqual(result.provider, provider)
                self.assertIn("SCRIPT_URL", result.evidence)
                self.assertFalse(result.application_supported)

    def test_greenhouse_behind_custom_careers_domain_maps_visible_site_to_ats(self):
        # Spec section 65 example: visible careers.<company> backed by Greenhouse.
        page = ('<html><body><iframe src="https://boards.greenhouse.io/northwind">'
                '</iframe></body></html>')
        result = detect_ats("https://careers.acme-fixture.example/", page)
        self.assertEqual(result.status, "MATCH")
        self.assertEqual(result.provider, "greenhouse")
        self.assertEqual(result.visible_careers_url, "https://careers.acme-fixture.example/")
        self.assertIn("BOARD_LINK", result.evidence)
        self.assertFalse(result.application_supported)

    def test_lookalike_suffix_userinfo_and_javascript_endpoints_never_identify(self):
        for provider, endpoint in sorted(VENDOR_ENDPOINTS.items()):
            host = endpoint.split("://", 1)[1].split("/", 1)[0]
            registrable = ".".join(host.split(".")[-2:])
            hostile = (
                f"https://{host}.attacker-fixture.example/apply",
                f"https://attacker-fixture.example/{host}/apply",
                f"https://fake{registrable}/apply",
                f"https://{host}@attacker-fixture.example/apply",
                f"https://attacker-fixture.example@{host}/apply",
                f"javascript://{host}/apply",
            )
            for url in hostile:
                with self.subTest(provider=provider, endpoint=url):
                    for markup in (_form_page(url), _script_page(url)):
                        result = detect_ats(CUSTOM_CAREERS_URL, markup)
                        self.assertNotEqual(result.status, "MATCH", result)
                        self.assertNotIn(provider, {c.provider for c in result.candidates})
                        self.assertIsNone(result.provider)
                        self.assertFalse(result.application_supported)


if __name__ == "__main__":
    unittest.main()
