"""Adversarial corroboration controls; connected admission is tested separately."""
from copy import deepcopy
import json
import unittest

import httpx

from services.company_discovery.domain_acquisition import corroborated_job_page
from services.company_discovery.domains import resolve_official_domain
from services.company_discovery.search import search_company_careers


class NativeJobPageCorroborationTests(unittest.TestCase):
    def test_exact_reciprocal_job_identity_is_required(self):
        url = 'https://employer.example/careers/python?gh_jid=1234'
        proof = dict(website=url, native_job_id='1234', title='Python Engineer', tenant='example')
        node = {'@type': 'JobPosting', 'identifier': {'value': '1234'},
            'title': 'Python Engineer', 'url': url,
            'hiringOrganization': {'name': 'Example Employer', 'url': 'https://employer.example/'}}
        native = '<a href="https://job-boards.greenhouse.io/example/jobs/1234">Apply</a>'
        def response(value, links=native, final=url):
            return httpx.Response(200, text='<script type="application/ld+json">' +
                json.dumps(value) + '</script>' + links, request=httpx.Request('GET', final))
        self.assertTrue(corroborated_job_page(proof, 'Example Employer', response(node)))
        variants = []
        for key, value in [('identifier', {'value': '999'}), ('title', 'Different job'),
                           ('url', 'https://employer.example/different')]:
            variants.append((key, {**node, key: value}, native, url))
        for key, value in [('name', 'Different Employer'), ('url', 'https://directory.example/')]:
            other = deepcopy(node)
            other['hiringOrganization'][key] = value
            variants.append(('organization-' + key, other, native, url))
        variants.extend([
            ('missing-organization', {key: value for key, value in node.items() if key != 'hiringOrganization'}, native, url),
            ('ambiguous-jsonld', [node, node], native, url),
            ('cross-origin-final', node, native, 'https://another.example/careers/python'),
            ('no-reciprocal-link', node, '', url),
            ('board-only', node, '<a href="https://job-boards.greenhouse.io/example">Jobs</a>', url),
            ('wrong-requisition', node, native.replace('/1234', '/999'), url),
            ('wrong-tenant', node, native.replace('/example/', '/other/'), url),
            ('conflicting-tenants', node, native + native.replace('/example/', '/other/'), url),
            ('mixed-provider', node, native + '<a href="https://jobs.lever.co/other">Jobs</a>', url),
            ('lookalike-provider', node, native.replace('greenhouse.io/', 'greenhouse.io.evil.example/'), url),
            ('userinfo-provider', node, native.replace('job-boards.greenhouse.io', 'user@job-boards.greenhouse.io'), url),
        ])
        for name, value, links, final in variants:
            with self.subTest(name=name):
                self.assertFalse(corroborated_job_page(proof, 'Example Employer', response(value, links, final)))


class OfficialDomainEvidenceReconciliationTests(unittest.TestCase):
    """MJ-REQ-060: the seven documented tiers, ties, and intermediary rejection."""

    LADDER = (
        ("FIRST_PARTY_JOB_LINK", "VERIFIED", 0.99),
        ("VERIFIED_EXISTING_DOMAIN", "VERIFIED", 0.99),
        ("ATS_COMPANY_METADATA", "VERIFIED", 0.98),
        ("OFFICIAL_CAREER_REDIRECT", "VERIFIED", 0.96),
        ("OFFICIAL_STRUCTURED_METADATA", "VERIFIED", 0.92),
        ("CONFIGURED_WEB_SEARCH", "CANDIDATE", 0.65),
        ("PUBLIC_METADATA", "CANDIDATE", 0.55),
    )

    def _tier_candidates(self):
        return [
            {
                "url": f"https://tier-{index}.example/careers",
                "method": method,
                "source_type": "EMPLOYER",
                "evidence": [f"synthetic:{method}"],
            }
            for index, (method, _status, _confidence) in enumerate(self.LADDER)
        ]

    def test_seven_documented_tiers_resolve_in_declared_order_in_both_directions(self):
        candidates = self._tier_candidates()
        for start, (expected_method, expected_status, expected_confidence) in enumerate(self.LADDER):
            expected_domain = f"tier-{start}.example"
            for label, ordered in (
                ("forward", candidates[start:]),
                ("reversed", list(reversed(candidates[start:]))),
            ):
                with self.subTest(method=expected_method, order=label):
                    result = resolve_official_domain(list(ordered))
                    self.assertEqual(result["status"], expected_status)
                    self.assertEqual(result["domain"], expected_domain)
                    self.assertEqual(result["method"], expected_method)
                    self.assertEqual(result["confidence"], expected_confidence)

    def test_same_tier_conflict_stays_ambiguous_for_every_documented_tier(self):
        for method, _status, expected_confidence in self.LADDER:
            with self.subTest(method=method):
                fallback = ("CANDIDATE_DOMAIN_UNVERIFIED" if method == "PUBLIC_METADATA"
                            else "PUBLIC_METADATA")
                result = resolve_official_domain([
                    {"domain": "bravo.example", "method": method, "evidence": ["ev-b"]},
                    {"domain": "alpha.example", "method": method, "evidence": ["ev-a"]},
                    {"domain": "fallback.example", "method": fallback,
                     "evidence": ["ev-c"]},
                ])
                self.assertEqual(result["status"], "AMBIGUOUS")
                self.assertEqual(result["domain"], "")
                self.assertEqual(result["confidence"], expected_confidence)
                self.assertEqual(result["evidence"], ["EQUAL_RANK_DOMAIN_CANDIDATES"])
                self.assertEqual(result["candidates"], ["alpha.example", "bravo.example"])

    def test_directory_staffing_aggregator_and_third_party_identities_are_terminal(self):
        blocked = [
            {"domain": "linkedin.com", "method": "FIRST_PARTY_JOB_LINK",
             "source_type": "EMPLOYER"},
            {"url": "https://www.linkedin.com/company/acme",
             "method": "ATS_COMPANY_METADATA"},
            {"url": "https://sub.crunchbase.com/organization/acme",
             "method": "OFFICIAL_STRUCTURED_METADATA"},
            {"url": "https://ca.indeed.com/cmp/Acme", "method": "FIRST_PARTY_JOB_LINK"},
            {"domain": "glassdoor.com", "method": "VERIFIED_EXISTING_DOMAIN"},
            {"domain": "directory.example", "method": "FIRST_PARTY_JOB_LINK",
             "source_type": "DIRECTORY"},
            {"domain": "staffing.example", "method": "FIRST_PARTY_JOB_LINK",
             "source_type": "staffing-agency"},
            {"domain": "aggregator.example", "method": "FIRST_PARTY_JOB_LINK",
             "source_type": "AGGREGATOR"},
            {"domain": "third-party.example", "method": "FIRST_PARTY_JOB_LINK",
             "source_type": "THIRD_PARTY"},
            {"domain": "board.example", "method": "OFFICIAL_CAREER_REDIRECT",
             "source_type": "JOB_BOARD"},
            {"domain": "recruiter.example", "method": "PUBLIC_METADATA",
             "source_type": "RECRUITER"},
            {"domain": "agency.example", "method": "CONFIGURED_WEB_SEARCH",
             "source_type": "EMPLOYMENT_AGENCY"},
        ]
        for candidate in blocked:
            with self.subTest(candidate=candidate):
                result = resolve_official_domain([candidate])
                self.assertEqual(result["status"], "NOT_FOUND")
                self.assertEqual(result["domain"], "")
                self.assertEqual(result["confidence"], 0.0)

        employer = {"domain": "acme.example", "method": "OFFICIAL_CAREER_REDIRECT",
                    "source_type": "EMPLOYER"}
        self.assertEqual(resolve_official_domain([*blocked, employer])["domain"],
                         "acme.example")
        self.assertEqual(resolve_official_domain([*blocked, employer])["status"],
                         "VERIFIED")

    def test_configured_search_double_is_local_deterministic_and_candidate_only(self):
        class ConfiguredSearchDouble:
            provider_id = "synthetic-configured-search"

            def __init__(self):
                self.calls = []

            def search(self, query, *, limit):
                self.calls.append((query, limit))
                return [
                    {"url": "https://www.employer.example/careers",
                     "title": "Example Employer careers",
                     "snippet": "Synthetic controlled search result."},
                    {"url": "https://www.linkedin.com/company/example",
                     "title": "Example Employer on LinkedIn",
                     "snippet": "Synthetic intermediary search result."},
                ]

        provider = ConfiguredSearchDouble()
        results = search_company_careers("Example Employer", provider)
        self.assertEqual(provider.calls, [("Example Employer careers jobs", 5)])
        self.assertEqual(len(results), 2)
        self.assertEqual({result.provider for result in results},
                         {"synthetic-configured-search"})
        self.assertEqual(results[0].url, "https://www.employer.example/careers")

        result = resolve_official_domain([
            {"url": item.url, "method": "CONFIGURED_WEB_SEARCH", "source_type": "EMPLOYER",
             "evidence": list(item.evidence)}
            for item in results
        ])
        self.assertEqual(result["status"], "CANDIDATE")
        self.assertEqual(result["domain"], "employer.example")
        self.assertEqual(result["method"], "CONFIGURED_WEB_SEARCH")
        self.assertEqual(result["confidence"], 0.65)
