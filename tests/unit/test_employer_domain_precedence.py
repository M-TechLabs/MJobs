"""MJ-REQ-060: deterministic official domain evidence precedence and exclusions.

Exercises ``resolve_official_domain`` with synthetic, offline evidence only.
"""
import unittest

from services.company_discovery.domains import normalize_domain, resolve_official_domain


class EmployerDomainPrecedenceTests(unittest.TestCase):
    def test_precedence_ladder_is_deterministic_across_all_tiers(self):
        ladder = [
            ("FIRST_PARTY_JOB_LINK", "VERIFIED", 0.99),
            ("VERIFIED_EXISTING_DOMAIN", "VERIFIED", 0.99),
            ("ATS_COMPANY_METADATA", "VERIFIED", 0.98),
            ("OFFICIAL_CAREER_REDIRECT", "VERIFIED", 0.96),
            ("OFFICIAL_STRUCTURED_METADATA", "VERIFIED", 0.92),
            ("CONFIGURED_WEB_SEARCH", "CANDIDATE", 0.65),
            ("PUBLIC_METADATA", "CANDIDATE", 0.55),
            ("CANDIDATE_DOMAIN_UNVERIFIED", "CANDIDATE", 0.45),
        ]
        all_candidates = [
            {
                "url": f"https://www.tier-{index}.example/careers",
                "method": method,
                "source_type": "EMPLOYER",
                "evidence": [f"synthetic:{method}"],
            }
            for index, (method, _, _) in enumerate(ladder)
        ]

        for start_index, (expected_method, expected_status, expected_conf) in enumerate(ladder):
            remaining = all_candidates[start_index:]
            with self.subTest(method=expected_method, order="forward"):
                result = resolve_official_domain(remaining)
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["domain"], f"tier-{start_index}.example")
                self.assertEqual(result["method"], expected_method)
                self.assertEqual(result["confidence"], expected_conf)
            with self.subTest(method=expected_method, order="reversed"):
                result = resolve_official_domain(list(reversed(remaining)))
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["domain"], f"tier-{start_index}.example")
                self.assertEqual(result["method"], expected_method)
                self.assertEqual(result["confidence"], expected_conf)

    def test_equal_confidence_and_same_tier_conflicts_remain_unresolved(self):
        for method, expected_conf in (
            ("FIRST_PARTY_JOB_LINK", 0.99),
            ("VERIFIED_EXISTING_DOMAIN", 0.99),
            ("OFFICIAL_CAREER_REDIRECT", 0.96),
            ("OFFICIAL_STRUCTURED_METADATA", 0.92),
            ("CONFIGURED_WEB_SEARCH", 0.65),
        ):
            with self.subTest(method=method):
                result = resolve_official_domain([
                    {"domain": "bravo.example", "method": method, "evidence": ["ev-b"]},
                    {"domain": "alpha.example", "method": method, "evidence": ["ev-a"]},
                    {"domain": "fallback.example", "method": "PUBLIC_METADATA", "evidence": ["ev-c"]},
                ])
                self.assertEqual(result["status"], "AMBIGUOUS")
                self.assertEqual(result["domain"], "")
                self.assertEqual(result["confidence"], expected_conf)
                self.assertEqual(result["evidence"], ["EQUAL_RANK_DOMAIN_CANDIDATES"])
                self.assertEqual(result["candidates"], ["alpha.example", "bravo.example"])

    def test_distinct_subdomains_conflict_while_www_variants_unify(self):
        subdomain_conflict = resolve_official_domain([
            {"url": "https://careers.northstar.example/jobs", "method": "OFFICIAL_CAREER_REDIRECT"},
            {"url": "https://jobs.northstar.example/openings", "method": "OFFICIAL_CAREER_REDIRECT"},
        ])
        self.assertEqual(subdomain_conflict["status"], "AMBIGUOUS")
        self.assertEqual(
            subdomain_conflict["candidates"],
            ["careers.northstar.example", "jobs.northstar.example"],
        )

        unified = resolve_official_domain([
            {"url": "https://www.northstar.example/careers", "method": "OFFICIAL_CAREER_REDIRECT"},
            {"domain": "northstar.example", "method": "OFFICIAL_CAREER_REDIRECT"},
        ])
        self.assertEqual(unified["status"], "VERIFIED")
        self.assertEqual(unified["domain"], "northstar.example")

    def test_directory_staffing_and_aggregator_intermediaries_are_rejected_as_sole_evidence(self):
        blocked_candidates = [
            {"domain": "linkedin.com", "method": "FIRST_PARTY_JOB_LINK", "source_type": "EMPLOYER"},
            {"url": "https://www.linkedin.com/company/acme", "method": "ATS_COMPANY_METADATA"},
            {"url": "https://sub.crunchbase.com/organization/acme", "method": "OFFICIAL_STRUCTURED_METADATA"},
            {"url": "https://ca.indeed.com/cmp/Acme", "method": "FIRST_PARTY_JOB_LINK"},
            {"domain": "glassdoor.com", "method": "VERIFIED_EXISTING_DOMAIN"},
            {"domain": "directory.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "DIRECTORY"},
            {"domain": "dir-ws.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": " directory "},
            {"domain": "staffing.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "STAFFING_AGENCY"},
            {"domain": "agency-space.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "staffing agency"},
            {"domain": "agency-hyphen.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "staffing-agency"},
            {"domain": "agency-mixed-1.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "staffing_-agency"},
            {"domain": "agency-mixed-2.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "staffing _ agency"},
            {"domain": "agency-mixed-3.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "staffing_ - _agency"},
            {"domain": "agency-double.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "staffing__agency"},
            {"domain": "dir-mixed.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": " -_directory_- "},
            {"domain": "aggregator.example", "method": "FIRST_PARTY_JOB_LINK", "source_type": "AGGREGATOR"},
        ]
        for candidate in blocked_candidates:
            with self.subTest(candidate=candidate):
                result = resolve_official_domain([candidate])
                self.assertEqual(result["status"], "NOT_FOUND")
                self.assertEqual(result["domain"], "")
                self.assertEqual(result["confidence"], 0.0)

        with_employer = resolve_official_domain([
            *blocked_candidates,
            {"domain": "acme.example", "method": "OFFICIAL_CAREER_REDIRECT", "source_type": "EMPLOYER"},
        ])
        self.assertEqual(with_employer["status"], "VERIFIED")
        self.assertEqual(with_employer["domain"], "acme.example")
        self.assertEqual(with_employer["method"], "OFFICIAL_CAREER_REDIRECT")

    def test_unsafe_destinations_do_not_become_verified_or_candidate_domains(self):
        unsafe_values = [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://employer.example/jobs",
            "mailto:jobs@employer.example",
            "https://user:secret@employer.example/jobs",
            "https://employer.example:8443/careers",
            "http://localhost/careers",
            "https://portal.localhost/jobs",
            "https://intranet.local/jobs",
            "https://service.internal/jobs",
            "http://127.0.0.1/careers",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/careers",
            "intranet",
        ]
        for value in unsafe_values:
            with self.subTest(value=value):
                result = resolve_official_domain([
                    {"url": value, "method": "FIRST_PARTY_JOB_LINK", "source_type": "EMPLOYER"},
                ])
                self.assertEqual(result["status"], "NOT_FOUND")
                self.assertEqual(result["domain"], "")

        safe_fallback = resolve_official_domain([
            {"url": "http://127.0.0.1/careers", "method": "FIRST_PARTY_JOB_LINK"},
            {"url": "https://safe-employer.example/careers", "method": "CONFIGURED_WEB_SEARCH"},
        ])
        self.assertEqual(safe_fallback["status"], "CANDIDATE")
        self.assertEqual(safe_fallback["domain"], "safe-employer.example")

    def test_ambiguous_blank_domain_does_not_fall_back_to_url_while_valid_url_resolves(self):
        for bad_domain in ("   ", "\t\n", False, 0, []):
            with self.subTest(domain=bad_domain):
                rejected = resolve_official_domain([
                    {"domain": bad_domain, "url": "https://employer.example/jobs", "method": "ATS_COMPANY_METADATA"},
                ])
                self.assertEqual(rejected["status"], "NOT_FOUND")
                self.assertEqual(rejected["domain"], "")

        result = resolve_official_domain([
            None,
            "not-a-dict",
            {"domain": "employer.example", "method": "UNKNOWN_METHOD"},
            {"domain": "   ", "url": "https://ignored.example/jobs", "method": "ATS_COMPANY_METADATA"},
            {"url": "https://employer.example/jobs", "method": "ATS_COMPANY_METADATA"},
        ])
        self.assertEqual(result["status"], "VERIFIED")
        self.assertEqual(result["domain"], "employer.example")
        self.assertEqual(result["method"], "ATS_COMPANY_METADATA")

        none_domain = resolve_official_domain([
            {"domain": None, "url": "https://employer.example/jobs", "method": "ATS_COMPANY_METADATA"},
        ])
        self.assertEqual(none_domain["status"], "VERIFIED")
        self.assertEqual(none_domain["domain"], "employer.example")

    def test_absent_domain_url_fallback_rejects_embedded_host_whitespace_and_numeric_values(self):
        for bad_url in (
            "https://bad host.example/jobs",
            "https://bad\thost.example/jobs",
            "https://employer..example/jobs",
            "https://-employer.example/jobs",
            "https://@employer.example/jobs",
            "https://employer.example\\evil/jobs",
        ):
            for label, domain_kw in (
                ("missing", {}),
                ("null", {"domain": None}),
                ("empty", {"domain": ""}),
            ):
                with self.subTest(url=bad_url, domain_state=label):
                    result = resolve_official_domain([
                        {**domain_kw, "url": bad_url, "method": "  ATS_COMPANY_METADATA  "},
                    ])
                    self.assertEqual(result["status"], "NOT_FOUND")
                    self.assertEqual(result["domain"], "")

        for numeric_val in (1.5, "1.5", "https://1.5/jobs"):
            with self.subTest(numeric=numeric_val):
                self.assertEqual(normalize_domain(numeric_val), "")
                for key in ("domain", "url"):
                    result = resolve_official_domain([
                        {key: numeric_val, "method": "  ATS_COMPANY_METADATA  "},
                    ])
                    self.assertEqual(result["status"], "NOT_FOUND")
                    self.assertEqual(result["domain"], "")

        for label, domain_kw in (
            ("missing", {}),
            ("null", {"domain": None}),
            ("empty", {"domain": ""}),
        ):
            with self.subTest(valid_fallback=label):
                valid = resolve_official_domain([
                    {**domain_kw, "url": "  https://www.employer.example/jobs  ", "method": "  ATS_COMPANY_METADATA  "},
                ])
                self.assertEqual(valid["status"], "VERIFIED")
                self.assertEqual(valid["domain"], "employer.example")
                self.assertEqual(valid["method"], "ATS_COMPANY_METADATA")

        self.assertEqual(normalize_domain("https://münchen.example/jobs"), "münchen.example")
        self.assertEqual(normalize_domain("https://www.münchen.example/jobs"), "münchen.example")
        self.assertEqual(normalize_domain("https://xn--mnchen-3ya.example/jobs"), "xn--mnchen-3ya.example")
        self.assertEqual(normalize_domain("https://münchen\u3002example/jobs"), "")


if __name__ == "__main__":
    unittest.main()
