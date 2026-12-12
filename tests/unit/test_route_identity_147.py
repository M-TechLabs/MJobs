"""Focused route identity regressions for MJ-REQ-146."""

import unittest

from services.applications.form_review_providers import normalize_application_route


class RouteIdentity147Tests(unittest.TestCase):
    def normalize(self, url, **metadata):
        return normalize_application_route("greenhouse", url, route_metadata=metadata or None)

    def test_tracking_links_share_provider_tenant_requisition_identity(self):
        first = self.normalize("https://boards.greenhouse.io/Acme/jobs/17?gh_src=email")
        second = self.normalize("https://job-boards.greenhouse.io/acme/jobs/17?utm_source=weekly")
        self.assertIsNotNone(first)
        self.assertEqual(first["url"], second["url"])
        self.assertEqual((first["provider"], first["tenant"], first["requisition"]),
                         ("greenhouse", "acme", "17"))

    def test_tenant_and_requisition_are_identity_boundaries(self):
        base = self.normalize("https://boards.greenhouse.io/acme/jobs/17")
        other_tenant = self.normalize("https://boards.greenhouse.io/other/jobs/17")
        other_req = self.normalize("https://boards.greenhouse.io/acme/jobs/18")
        lever = normalize_application_route("lever", "https://jobs.lever.co/acme/00000000-0000-0000-0000-000000000017")
        identities = {(r["provider"], r["tenant"], r["requisition"])
                      for r in (base, other_tenant, other_req, lever)}
        self.assertEqual(len(identities), 4)

    def test_missing_malformed_and_conflicting_identity_fails_closed(self):
        for url in (
            "https://boards.greenhouse.io/acme/jobs/",
            "https://boards.greenhouse.io/acme/jobs/17/extra",
            "https://boards.greenhouse.io/acme/jobs/17%2Fother",
        ):
            with self.subTest(url=url):
                self.assertIsNone(self.normalize(url))
        url = "https://boards.greenhouse.io/acme/jobs/17"
        self.assertIsNone(self.normalize(url, tenant="other"))
        self.assertIsNone(self.normalize(url, requisition="18"))
