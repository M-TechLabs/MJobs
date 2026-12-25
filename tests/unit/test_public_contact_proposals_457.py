"""Public-source proposal path acceptance cases for MJ-REF-046."""
import json
import unittest

import pytest

from apps.api.contact_proposals import ContactProposalPublicSourcesCreate
from fixtures.public_contact_source_client import FixturePublicSourceFactory
from services.company_discovery.public_contact_proposals import (
    MAX_JSON_DEPTH,
    MAX_PAGE_BYTES,
    MAX_PUBLIC_SOURCES,
    discover_public_source_proposals,
    extract_public_person_evidence,
)


class PublicContactProposal457Tests(unittest.TestCase):
    def scope(self):
        return {
            "profile_id": "profile-synthetic-1",
            "company_id": "company-synthetic-1",
            "company_purpose": "Platform reliability hiring",
            "job_id": "job-synthetic-1",
            "job_role": "Senior Reliability Engineer",
        }

    def source(self, source_id="source-1", url="https://careers.example.test/team",
               source_type="EMPLOYER_TEAM_PAGE", enabled=True):
        return {
            "source_id": source_id,
            "source_type": source_type,
            "url": url,
            "enabled": enabled,
        }

    def propose(self, factory, *sources, **changes):
        options = {
            **self.scope(),
            "sources": list(sources),
            "observed_at": "2026-12-14T15:00:00Z",
            "client_factory": factory,
        }
        options.update(changes)
        return discover_public_source_proposals(**options)

    def test_public_source_records_provenance_role_evidence_and_uncertainty(self):
        url = "https://careers.example.test/team"
        factory = FixturePublicSourceFactory({url: "team_page_complete.html"})
        result = self.propose(factory, self.source(url=url))
        self.assertEqual(result["outbound_action"], "NONE")
        self.assertEqual(result["observed_at"], "2026-12-14T15:00:00+00:00")
        self.assertEqual(result["sources"], [{
            "source_id": "source-1",
            "source_type": "EMPLOYER_TEAM_PAGE",
            "url": url,
            "status": "FETCHED",
            "reason": None,
            "observations": 1,
        }])
        self.assertEqual(factory.client_creations, [url])
        self.assertEqual(factory.get_calls, [url])
        self.assertEqual(factory.closed, [url])
        proposal = result["proposals"][0]
        self.assertEqual(proposal["attributed_name"], "Riley Example")
        self.assertEqual(proposal["role_excerpt"],
                         "Riley Example, hiring manager for the reliability team.")
        self.assertEqual(proposal["source_reference"], url)
        self.assertEqual(proposal["observed_at"], "2026-12-14T15:00:00+00:00")
        self.assertEqual(proposal["disposition"], "AWAITING_USER_REVIEW")
        self.assertEqual(proposal["review_reasons"], [])
        self.assertEqual(proposal["origin"], {
            "kind": "PUBLIC_SOURCE",
            "source_id": "source-1",
            "source_type": "EMPLOYER_TEAM_PAGE",
            "requested_url": url,
            "source_url": url,
        })
        self.assertEqual(proposal["uncertainty"], {"level": "LOW", "reasons": []})
        handoff = proposal["crm_handoff"]
        self.assertEqual(handoff["status"], "NOT_REVIEWED")
        self.assertFalse(handoff["candidate"]["user_reviewed"])
        self.assertEqual(handoff["candidate"]["role_evidence"], proposal["role_excerpt"])
        self.assertEqual(handoff["candidate"]["source_reference"], url)
        self.assertIsNone(handoff["candidate"]["reviewed_at"])
        serialized = json.dumps(result)
        self.assertNotIn("email", serialized)
        self.assertNotIn("profile_url", serialized)

    def test_role_evidence_without_recruiter_label_is_low_uncertainty(self):
        url = "https://careers.example.test/engineering"
        factory = FixturePublicSourceFactory({url: "team_page_ambiguous_role.html"})
        proposal = self.propose(factory, self.source(url=url))["proposals"][0]
        self.assertEqual(proposal["attributed_name"], "Jordan Example")
        self.assertEqual(proposal["role_excerpt"], "Engineering Manager")
        self.assertEqual(proposal["disposition"], "AWAITING_USER_REVIEW")
        self.assertEqual(proposal["review_reasons"], [])
        self.assertEqual(proposal["uncertainty"], {"level": "LOW", "reasons": []})
        self.assertEqual(proposal["crm_handoff"]["status"], "NOT_REVIEWED")

    def test_conflicting_identities_without_recruiter_label_still_require_review(self):
        url = "https://careers.example.test/engineering"
        factory = FixturePublicSourceFactory({url: "team_page_ambiguous_role.html"})
        proposal = self.propose(
            factory, self.source(url=url), other_request_names=["Casey Example"])["proposals"][0]
        self.assertEqual(proposal["role_excerpt"], "Engineering Manager")
        self.assertEqual(proposal["disposition"], "REVIEW_REQUIRED")
        self.assertEqual(proposal["review_reasons"], ["CONFLICTING_IDENTITIES"])
        self.assertIsNone(proposal["crm_handoff"])
        self.assertEqual(proposal["uncertainty"], {
            "level": "HIGH", "reasons": ["IDENTITY_CONFLICT"],
        })

    def test_missing_identity_evidence_is_review_required_and_never_invented(self):
        missing_name = "https://careers.example.test/recruiting"
        missing_role = "https://careers.example.test/people"
        factory = FixturePublicSourceFactory({
            missing_name: "team_page_missing_name.html",
            missing_role: "team_page_missing_role.html",
        })
        result = self.propose(
            factory, self.source("name-source", missing_name),
            self.source("role-source", missing_role))
        name_proposal, role_proposal = result["proposals"]
        self.assertIsNone(name_proposal["attributed_name"])
        self.assertEqual(name_proposal["role_excerpt"], "Recruiter for the reliability team.")
        self.assertEqual(name_proposal["review_reasons"], ["MISSING_ATTRIBUTED_NAME"])
        self.assertEqual(name_proposal["disposition"], "REVIEW_REQUIRED")
        self.assertIsNone(name_proposal["crm_handoff"])
        self.assertEqual(name_proposal["uncertainty"], {
            "level": "HIGH", "reasons": ["IDENTITY_MISSING"],
        })
        self.assertEqual(role_proposal["attributed_name"], "Taylor Example")
        self.assertIsNone(role_proposal["role_excerpt"])
        self.assertEqual(role_proposal["review_reasons"], ["MISSING_ROLE_EXCERPT"])
        self.assertEqual(role_proposal["disposition"], "REVIEW_REQUIRED")
        self.assertIsNone(role_proposal["crm_handoff"])
        self.assertEqual(role_proposal["uncertainty"], {
            "level": "HIGH", "reasons": ["ROLE_EVIDENCE_MISSING"],
        })

    def test_differing_names_on_one_public_page_require_review(self):
        url = "https://careers.example.test/hiring-team"
        factory = FixturePublicSourceFactory({url: "team_page_conflicting.html"})
        proposals = self.propose(factory, self.source(url=url))["proposals"]
        self.assertEqual([p["attributed_name"] for p in proposals],
                         ["Riley Example", "Casey Example"])
        for proposal in proposals:
            self.assertEqual(proposal["disposition"], "REVIEW_REQUIRED")
            self.assertEqual(proposal["review_reasons"], ["CONFLICTING_IDENTITIES"])
            self.assertIsNone(proposal["crm_handoff"])
            self.assertEqual(proposal["uncertainty"], {
                "level": "HIGH", "reasons": ["IDENTITY_CONFLICT"],
            })

    def test_other_request_names_conflict_applies_to_public_proposals(self):
        url = "https://careers.example.test/team"
        factory = FixturePublicSourceFactory({url: "team_page_complete.html"})
        proposal = self.propose(
            factory, self.source(url=url), other_request_names=["Casey Example"])["proposals"][0]
        self.assertEqual(proposal["disposition"], "REVIEW_REQUIRED")
        self.assertIn("CONFLICTING_IDENTITIES", proposal["review_reasons"])
        self.assertIsNone(proposal["crm_handoff"])

    def test_blocked_and_disabled_sources_are_never_fetched_or_echoed_with_credentials(self):
        factory = FixturePublicSourceFactory()
        with_credentials = "https://user:pass@careers.example.test/team"
        result = self.propose(
            factory,
            self.source("social", "https://www.linkedin.com/in/synthetic-person"),
            self.source("type", "https://careers.example.test/directory",
                        source_type="LINKEDIN_PEOPLE_SEARCH"),
            self.source("insecure", "http://careers.example.test/team"),
            self.source("credentials", with_credentials),
            self.source("disabled", "https://careers.example.test/team", enabled=False),
        )
        self.assertEqual(factory.client_creations, [])
        self.assertEqual(factory.get_calls, [])
        self.assertEqual(result["proposals"], [])
        self.assertEqual(result["evidence_count"], 0)
        by_id = {row["source_id"]: row for row in result["sources"]}
        self.assertEqual((by_id["social"]["status"], by_id["social"]["reason"]),
                         ("BLOCKED", "SOURCE_HOST_BLOCKED"))
        self.assertEqual((by_id["type"]["status"], by_id["type"]["reason"]),
                         ("BLOCKED", "SOURCE_TYPE_BLOCKED"))
        self.assertEqual((by_id["insecure"]["status"], by_id["insecure"]["reason"]),
                         ("BLOCKED", "SOURCE_URL_NOT_HTTPS"))
        self.assertEqual((by_id["credentials"]["status"], by_id["credentials"]["reason"]),
                         ("BLOCKED", "SOURCE_URL_INVALID"))
        self.assertIsNone(by_id["credentials"]["url"])
        self.assertEqual((by_id["disabled"]["status"], by_id["disabled"]["reason"]),
                         ("DISABLED", "SOURCE_NOT_ENABLED"))
        self.assertNotIn("pass", json.dumps(result))

    def test_blocked_hosts_and_unsafe_url_forms_fail_closed(self):
        factory = FixturePublicSourceFactory()
        cases = [
            ("aggregator", "https://www.indeed.com/cmp/synthetic", "SOURCE_HOST_BLOCKED"),
            ("social", "https://wellfound.com/company/synthetic", "SOURCE_HOST_BLOCKED"),
            ("shared_ats", "https://boards.greenhouse.io/synthetic", "SOURCE_HOST_BLOCKED"),
            ("loopback", "https://127.0.0.1/team", "SOURCE_HOST_BLOCKED"),
            ("localhost", "https://localhost/team", "SOURCE_HOST_BLOCKED"),
            ("port", "https://careers.example.test:8443/team", "SOURCE_URL_INVALID"),
            ("fragment", "https://careers.example.test/team#people", "SOURCE_URL_INVALID"),
        ]
        for source_id, url, reason in cases:
            with self.subTest(source_id=source_id):
                result = self.propose(factory, self.source(source_id, url))
                self.assertEqual(result["sources"][0]["status"], "BLOCKED")
                self.assertEqual(result["sources"][0]["reason"], reason)
        self.assertEqual(factory.client_creations, [])

    def test_request_limit_stops_after_three_fetches_and_keeps_input_order(self):
        urls = [f"https://careers.example.test/team-{index}" for index in range(1, 6)]
        factory = FixturePublicSourceFactory({
            url: "team_page_complete.html" for url in urls
        })
        result = self.propose(
            factory, *[self.source(f"source-{index}", url)
                       for index, url in enumerate(urls, start=1)])
        self.assertEqual([row["status"] for row in result["sources"]],
                         ["FETCHED", "FETCHED", "FETCHED", "REQUEST_LIMIT", "REQUEST_LIMIT"])
        for row in result["sources"][3:]:
            self.assertEqual(row["reason"], "PUBLIC_SOURCE_REQUEST_LIMIT")
            self.assertEqual(row["observations"], 0)
        self.assertEqual(factory.client_creations, [urls[0]])
        self.assertEqual(factory.get_calls, urls[:3])
        self.assertEqual(factory.closed, [urls[0]])
        self.assertEqual(len(result["proposals"]), 3)
        self.assertEqual(len({p["attributed_name"] for p in result["proposals"]}), 1)

    def test_enabled_sources_on_same_host_share_one_bounded_client(self):
        urls = [f"https://careers.example.test/team-{index}" for index in range(1, 4)]
        factory = FixturePublicSourceFactory({
            url: "team_page_complete.html" for url in urls
        })
        result = self.propose(
            factory, *[self.source(f"source-{index}", url)
                       for index, url in enumerate(urls, start=1)])
        self.assertEqual([row["status"] for row in result["sources"]],
                         ["FETCHED", "FETCHED", "FETCHED"])
        self.assertEqual(factory.client_creations, [urls[0]])
        self.assertEqual(factory.get_calls, urls)
        self.assertEqual(factory.closed, [urls[0]])

        other_host = "https://jobs.example.test/team"
        separate = FixturePublicSourceFactory({
            urls[0]: "team_page_complete.html",
            other_host: "team_page_complete.html",
        })
        separate_result = self.propose(
            separate, self.source("careers", urls[0]), self.source("jobs", other_host))
        self.assertEqual([row["status"] for row in separate_result["sources"]],
                         ["FETCHED", "FETCHED"])
        self.assertEqual(separate.client_creations, [urls[0], other_host])
        self.assertEqual(separate.closed, [urls[0], other_host])

    def test_blocked_transport_reads_are_not_retried_and_produce_no_proposals(self):
        robots = "https://careers.example.test/robots-blocked"
        rate_limited = "https://careers.example.test/rate-limited"
        failed = "https://careers.example.test/server-error"
        factory = FixturePublicSourceFactory(
            errors={robots: "ROBOTS_DENIED"},
            statuses={rate_limited: 429, failed: 500},
        )
        result = self.propose(
            factory,
            self.source("robots", robots),
            self.source("rate", rate_limited),
            self.source("failed", failed),
        )
        by_id = {row["source_id"]: row for row in result["sources"]}
        self.assertEqual((by_id["robots"]["status"], by_id["robots"]["reason"]),
                         ("BLOCKED", "ROBOTS_DENIED"))
        self.assertEqual((by_id["rate"]["status"], by_id["rate"]["reason"]),
                         ("BLOCKED", "HTTP_STATUS_BLOCKED"))
        self.assertEqual((by_id["failed"]["status"], by_id["failed"]["reason"]),
                         ("FETCH_FAILED", "HTTP_STATUS_ERROR"))
        self.assertEqual(result["proposals"], [])
        self.assertEqual(result["evidence_count"], 0)
        self.assertEqual(factory.client_creations, [robots])
        self.assertEqual(factory.get_calls, [robots, rate_limited, failed])
        self.assertEqual(factory.closed, [robots])

    def test_cross_origin_redirect_is_blocked_by_the_bounded_transport(self):
        redirected = "https://careers.example.test/redirected"
        factory = FixturePublicSourceFactory(
            {redirected: "team_page_complete.html"},
            final_urls={redirected: "https://elsewhere.example.test/team"},
        )
        result = self.propose(factory, self.source("redirect", redirected))
        self.assertEqual((result["sources"][0]["status"], result["sources"][0]["reason"]),
                         ("BLOCKED", "SOURCE_REDIRECT_BLOCKED"))
        self.assertEqual(result["proposals"], [])
        self.assertEqual(factory.get_calls, [redirected])

    def test_unusable_public_pages_yield_no_fabricated_proposals(self):
        empty = "https://careers.example.test/no-person"
        malformed = "https://careers.example.test/malformed"
        oversized_directory = "https://careers.example.test/directory"
        factory = FixturePublicSourceFactory({
            empty: "team_page_no_person.html",
            malformed: "team_page_malformed_jsonld.html",
            oversized_directory: "team_page_observation_limit.html",
        })
        result = self.propose(
            factory,
            self.source("empty", empty),
            self.source("malformed", malformed),
            self.source("directory", oversized_directory),
        )
        self.assertEqual([(row["status"], row["reason"]) for row in result["sources"]], [
            ("EMPTY", "NO_PUBLIC_PERSON_EVIDENCE"),
            ("EMPTY", "NO_PUBLIC_PERSON_EVIDENCE"),
            ("REJECTED", "PUBLIC_SOURCE_OBSERVATION_LIMIT"),
        ])
        self.assertEqual(result["proposals"], [])
        self.assertEqual(result["evidence_count"], 0)

    def test_deeply_nested_jsonld_is_rejected_instead_of_raising(self):
        nested = "[" * 5000 + "]" * 5000
        content = (
            '<!doctype html><html><head><script type="application/ld+json">'
            + nested
            + "</script></head><body></body></html>"
        ).encode("utf-8")
        extracted = extract_public_person_evidence(content)
        self.assertEqual(extracted, {
            "status": "REJECTED", "reason": "PUBLIC_SOURCE_JSON_DEPTH_LIMIT",
            "observations": [],
        })
        url = "https://careers.example.test/deep-jsonld"
        factory = FixturePublicSourceFactory({url: content})
        result = self.propose(factory, self.source(url=url))
        self.assertEqual(result["sources"][0]["status"], "REJECTED")
        self.assertEqual(result["sources"][0]["reason"], "PUBLIC_SOURCE_JSON_DEPTH_LIMIT")
        self.assertEqual(result["sources"][0]["observations"], 0)
        self.assertEqual(result["proposals"], [])
        self.assertEqual(result["evidence_count"], 0)
        self.assertEqual(factory.closed, [url])

    def test_jsonld_nesting_depth_bound_is_explicit_and_deterministic(self):
        person = '{"@type":"Person","name":"Nested Example","jobTitle":"Recruiter"}'
        allowed = "[" * (MAX_JSON_DEPTH - 1) + person + "]" * (MAX_JSON_DEPTH - 1)
        allowed_content = (
            '<!doctype html><html><head><script type="application/ld+json">'
            + allowed + "</script></head><body></body></html>"
        ).encode("utf-8")
        extracted = extract_public_person_evidence(allowed_content)
        self.assertEqual(extracted["status"], "FETCHED")
        self.assertEqual(extracted["observations"][0]["attributed_name"], "Nested Example")

        rejected = "[" * MAX_JSON_DEPTH + person + "]" * MAX_JSON_DEPTH
        rejected_content = (
            '<!doctype html><html><head><script type="application/ld+json">'
            + rejected + "</script></head><body></body></html>"
        ).encode("utf-8")
        self.assertEqual(extract_public_person_evidence(rejected_content), {
            "status": "REJECTED", "reason": "PUBLIC_SOURCE_JSON_DEPTH_LIMIT",
            "observations": [],
        })

    def test_page_size_limit_is_enforced_before_extraction(self):
        url = "https://careers.example.test/oversized"
        factory = FixturePublicSourceFactory({
            url: b"<html><body>" + b" " * (MAX_PAGE_BYTES + 1) + b"</body></html>",
        })
        result = self.propose(factory, self.source(url=url))
        self.assertEqual(result["sources"][0]["status"], "REJECTED")
        self.assertEqual(result["sources"][0]["reason"], "PUBLIC_SOURCE_PAGE_TOO_LARGE")
        self.assertEqual(result["proposals"], [])

    def test_oversized_role_excerpt_is_not_truncated_or_handed_off(self):
        url = "https://careers.example.test/long-role"
        factory = FixturePublicSourceFactory({url: "team_page_long_role.html"})
        proposal = self.propose(factory, self.source(url=url))["proposals"][0]
        self.assertEqual(proposal["attributed_name"], "Avery Example")
        self.assertIsNone(proposal["role_excerpt"])
        self.assertEqual(proposal["review_reasons"], ["MISSING_ROLE_EXCERPT"])
        self.assertIsNone(proposal["crm_handoff"])
        self.assertIn("ROLE_EXCERPT_TOO_LONG", proposal["uncertainty"]["reasons"])
        self.assertIn("ROLE_EVIDENCE_MISSING", proposal["uncertainty"]["reasons"])
        self.assertEqual(proposal["uncertainty"]["level"], "HIGH")

    def test_malformed_source_requests_are_rejected(self):
        factory = FixturePublicSourceFactory()
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_REQUIRED"):
            self.propose(factory)
        many = [self.source(f"source-{index}",
                            f"https://careers.example.test/team-{index}")
                for index in range(MAX_PUBLIC_SOURCES + 1)]
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_LIMIT"):
            self.propose(factory, *many)
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_UNSUPPORTED_FIELD"):
            self.propose(factory, {
                **self.source(),
                "headers": {"Authorization": "synthetic"},
                "cookies": "synthetic",
            })
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_DUPLICATE"):
            self.propose(factory, self.source(), self.source())
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_ENABLED_INVALID"):
            self.propose(factory, {**self.source(), "enabled": "yes"})
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_ID_INVALID"):
            self.propose(factory, self.source(" padded "))
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_TYPE_INVALID"):
            self.propose(factory, self.source(source_type=123))
        with self.assertRaisesRegex(ValueError, "PUBLIC_SOURCE_URL_INVALID"):
            self.propose(factory, self.source(url=123))
        self.assertEqual(factory.client_creations, [])


def test_public_source_api_schema_forbids_outbound_fields_and_bounds_sources():
    source = {
        "source_id": "source-1",
        "source_type": "EMPLOYER_TEAM_PAGE",
        "url": "https://careers.example.test/team",
    }
    payload = {
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "sources": [source],
        "request_id": "public-source-create",
    }
    value = ContactProposalPublicSourcesCreate.model_validate(payload)
    assert value.sources[0].enabled is False
    with pytest.raises(ValueError):
        ContactProposalPublicSourcesCreate.model_validate({
            **payload, "send_outreach": True,
        })
    with pytest.raises(ValueError):
        ContactProposalPublicSourcesCreate.model_validate({
            **payload, "sources": [{**source, "cookies": "synthetic"}],
        })
    with pytest.raises(ValueError):
        ContactProposalPublicSourcesCreate.model_validate({
            **payload,
            "sources": [{**source, "source_id": f"source-{i}",
                         "url": f"https://careers.example.test/team-{i}"}
                        for i in range(MAX_PUBLIC_SOURCES + 1)],
        })
