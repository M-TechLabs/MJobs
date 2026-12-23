"""Synthetic unit proof for MJ-REQ-147 destination resolution and explanation."""

import unittest

from services.dedupe.routes import (
    application_destination_explanation,
    canonical_ats_identity,
    canonical_destination_key,
    distinct_route_options,
    plan_application_routes,
)


def verified_route(route_id, *, requisition, url, provider="greenhouse",
                   tenant="acme", company_id="company-a"):
    return {
        "id": route_id,
        "job_id": "job-147",
        "company_id": company_id,
        "provider": provider,
        "tenant": tenant,
        "requisition": requisition,
        "url": url,
        "authority": "VERIFIED_ATS",
    }


class ApplyThroughAllSafety147Tests(unittest.TestCase):
    def test_four_source_listings_resolve_to_one_canonical_ats_destination(self):
        routes = [
            verified_route(
                "route-dice", requisition="dice-opaque-123",
                url="https://boards.greenhouse.io/Acme/jobs/123?utm_source=dice",
            ),
            verified_route(
                "route-hiring", requisition="hiring-opaque-123",
                url="https://job-boards.greenhouse.io/acme/jobs/123?gh_src=hiring",
            ),
            verified_route(
                "route-remote", requisition="remote-opaque-123",
                url="https://boards.greenhouse.io/acme/jobs/123",
            ),
            verified_route(
                "route-company", requisition="company-opaque-123",
                url="https://job-boards.greenhouse.io/Acme/jobs/123",
            ),
        ]
        self.assertEqual(
            {canonical_destination_key(route) for route in routes},
            {"ats:company-a:greenhouse:acme:123"},
        )
        options = distinct_route_options(routes)
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]["underlying_key"], "ats:company-a:greenhouse:acme:123")
        self.assertEqual(
            [alias["id"] for alias in options[0]["aliases"]],
            ["route-company", "route-dice", "route-hiring", "route-remote"],
        )
        plan = plan_application_routes(routes, "ALL_DISTINCT")
        self.assertEqual(plan["distinct_count"], 1)
        self.assertEqual(len(plan["selected"]), 1)

        postings = [
            {
                "id": "listing-dice",
                "source": "dice",
                "source_job_id": "dice-1",
                "application_url": "https://boards.greenhouse.io/acme/jobs/123",
            },
            {
                "id": "listing-hiring",
                "source": "hiringcafe",
                "source_job_id": "hiring-1",
                "application_url": "https://job-boards.greenhouse.io/acme/jobs/123?utm_source=hiring",
            },
            {
                "id": "listing-remote",
                "source": "remoterocket",
                "source_job_id": "remote-1",
                "application_url": "https://boards.greenhouse.io/Acme/jobs/123",
            },
            {
                "id": "listing-company",
                "source": "company-page",
                "source_job_id": "company-1",
                "application_url": "https://job-boards.greenhouse.io/acme/jobs/123",
            },
        ]
        explanation = application_destination_explanation(routes, postings)
        self.assertEqual(explanation["application_count"], 1)
        self.assertEqual(explanation["destination_count"], 1)
        self.assertEqual(explanation["source_listing_count"], 4)
        self.assertEqual(explanation["unmatched_source_listing_count"], 0)
        self.assertEqual(
            explanation["destinations"][0]["destination"],
            {
                "kind": "VERIFIED_ATS",
                "company_id": "company-a",
                "provider": "greenhouse",
                "tenant": "acme",
                "requisition": "123",
                "label": "greenhouse · acme · 123",
            },
        )
        self.assertEqual(
            explanation["destinations"][0]["source_posting_ids"],
            ["listing-company", "listing-dice", "listing-hiring", "listing-remote"],
        )
        self.assertEqual(explanation["route_choice_count"], 1)
        self.assertEqual(explanation["destinations"][0]["route_choice_count"], 1)
        self.assertIs(
            explanation["destinations"][0]["primary_for_application"], True,
        )
        self.assertEqual(
            explanation["primary_destination_key"],
            "ats:company-a:greenhouse:acme:123",
        )
        self.assertEqual(
            {row["destination_key"] for row in explanation["source_listings"]},
            {"ats:company-a:greenhouse:acme:123"},
        )
        self.assertIn("4 source listing(s) resolved to 1 application destination",
                      explanation["explanation"])
        self.assertIn("greenhouse · acme · 123", explanation["explanation"])

    def test_lever_tracking_aliases_collapse_through_canonical_identity(self):
        routes = [
            verified_route(
                "lever-a", provider="lever", tenant="global:acme",
                requisition="opaque-a",
                url="https://jobs.lever.co/acme/123e4567-e89b-12d3-a456-426614174000/apply",
            ),
            verified_route(
                "lever-b", provider="lever", tenant="global:acme",
                requisition="opaque-b",
                url="https://jobs.lever.co/acme/123E4567-E89B-12D3-A456-426614174000",
            ),
        ]
        options = distinct_route_options(routes)
        self.assertEqual(len(options), 1)
        self.assertEqual(
            options[0]["underlying_key"],
            "ats:company-a:lever:global:acme:123e4567-e89b-12d3-a456-426614174000",
        )

    def test_distinct_company_tenant_provider_and_requisition_remain_separate(self):
        routes = [
            verified_route(
                "base", requisition="opaque",
                url="https://boards.greenhouse.io/acme/jobs/123",
            ),
            verified_route(
                "other-req", requisition="opaque",
                url="https://boards.greenhouse.io/acme/jobs/124",
            ),
            verified_route(
                "other-tenant", requisition="opaque", tenant="acme-eu",
                url="https://boards.greenhouse.io/acme-eu/jobs/123",
            ),
            verified_route(
                "other-company", requisition="opaque", company_id="company-b",
                url="https://boards.greenhouse.io/acme/jobs/123",
            ),
            verified_route(
                "other-provider", requisition="123", provider="ashby",
                tenant="acme",
                url="https://jobs.ashbyhq.com/acme/123",
            ),
        ]
        options = distinct_route_options(routes)
        self.assertEqual(len(options), 5)
        self.assertEqual(
            {option["underlying_key"] for option in options},
            {
                "ats:company-a:greenhouse:acme:123",
                "ats:company-a:greenhouse:acme:124",
                "ats:company-a:greenhouse:acme-eu:123",
                "ats:company-b:greenhouse:acme:123",
                "ats:company-a:ashby:acme:123",
            },
        )
        explanation = application_destination_explanation(routes, [{
            "id": "unmatched-listing",
            "source": "mystery-board",
            "source_job_id": "mystery-1",
            "application_url": "https://mystery.example/listing/1",
        }])
        self.assertEqual(explanation["application_count"], 1)
        self.assertEqual(explanation["destination_count"], 5)
        self.assertEqual(explanation["route_choice_count"], 5)
        self.assertEqual(
            explanation["primary_destination_key"],
            "ats:company-a:ashby:acme:123",
        )
        self.assertEqual(explanation["unmatched_source_listing_count"], 1)
        self.assertIsNone(explanation["source_listings"][0]["destination_key"])
        self.assertEqual(
            explanation["source_listings"][0]["reason"],
            "UNMATCHED_SOURCE_RECORD",
        )
        self.assertIn("could not be matched to a saved route", explanation["explanation"])
        self.assertIn(
            "one application is prepared for this job",
            explanation["explanation"],
        )
        self.assertIn("5 route choices are recorded", explanation["explanation"])
        self.assertNotIn("prepared per destination", explanation["explanation"])

    def test_unrelated_posting_url_stays_unmatched_with_one_saved_route(self):
        routes = [verified_route(
            "only-route", requisition="opaque",
            url="https://boards.greenhouse.io/acme/jobs/123",
        )]
        explanation = application_destination_explanation(routes, [{
            "id": "unrelated-listing",
            "source": "unrelated-board",
            "source_job_id": "unrelated-1",
            "application_url": "https://unrelated.example/jobs/999",
        }])
        self.assertEqual(explanation["destination_count"], 1)
        self.assertEqual(explanation["application_count"], 1)
        self.assertEqual(explanation["unmatched_source_listing_count"], 1)
        self.assertEqual(
            explanation["destinations"][0]["source_listing_count"], 0,
        )
        self.assertEqual(
            explanation["destinations"][0]["source_posting_ids"], [],
        )
        listing = explanation["source_listings"][0]
        self.assertIsNone(listing["destination_key"])
        self.assertEqual(listing["reason"], "UNMATCHED_SOURCE_RECORD")
        self.assertIn("could not be matched to a saved route", explanation["explanation"])

    def test_workday_cluster_is_part_of_canonical_destination_identity(self):
        first = verified_route(
            "wd1-route", provider="workday", tenant="acme",
            requisition="R123",
            url="https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Platform-Engineer_R123",
        )
        fifth = verified_route(
            "wd5-route", provider="workday", tenant="acme",
            requisition="R123",
            url="https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Platform-Engineer_R123",
        )
        first_identity = canonical_ats_identity(first)
        fifth_identity = canonical_ats_identity(fifth)
        self.assertEqual(first_identity["host"], "acme.wd1.myworkdayjobs.com")
        self.assertEqual(fifth_identity["host"], "acme.wd5.myworkdayjobs.com")
        self.assertNotEqual(
            canonical_destination_key(first),
            canonical_destination_key(fifth),
        )
        options = distinct_route_options([first, fifth])
        self.assertEqual(len(options), 2)
        self.assertEqual(
            {option["underlying_key"] for option in options},
            {
                "ats:company-a:workday:acme:r123:acme.wd1.myworkdayjobs.com",
                "ats:company-a:workday:acme:r123:acme.wd5.myworkdayjobs.com",
            },
        )
        same_cluster_variant = verified_route(
            "wd1-alias", provider="workday", tenant="acme",
            requisition="R123",
            url="https://ACME.wd1.myworkdayjobs.com/en-us/careers/job/Platform-Engineer_r123?utm_source=board",
        )
        self.assertEqual(
            canonical_ats_identity(same_cluster_variant),
            first_identity,
        )

    def test_malformed_route_url_does_not_gain_verified_identity(self):
        malformed = verified_route(
            "malformed", requisition="opaque",
            url="https://boards.greenhouse.io/acme/jobs/123\u200b",
        )
        option = distinct_route_options([malformed])[0]
        self.assertEqual(option["underlying_key"], "employer:company-a:opaque")
        self.assertEqual(
            canonical_destination_key(malformed),
            "employer:company-a:opaque",
        )


if __name__ == "__main__":
    unittest.main()
