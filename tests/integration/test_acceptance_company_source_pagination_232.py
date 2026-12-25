"""Acceptance callers read every company source past the 100-row API page on SQLite."""
import copy
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from apps.api.main import create_app
from cli.acceptance_containment import _read_company_source_view
from cli.acceptance_employer import _sources as employer_sources
from cli.acceptance_monitoring import _company_source_rows
from cli.acceptance_public_employer import _sources as public_employer_sources
from fixtures.company_monitoring_stack import fetch_company_source_view
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


class AcceptanceCompanySourcePaginationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.store = Store(f"sqlite:///{(self.root / 'sources.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        companies, sources = [], []
        for index in range(105):
            company_id = f"company-{index:04d}"
            companies.append({"id": company_id, "name": f"Company {index:04d}",
                              "domain": f"{company_id}.example"})
            sources.append({
                "id": f"source-{index:04d}", "company_id": company_id, "provider": "rss",
                "tenant": f"{company_id}-0",
                "endpoint": f"https://{company_id}.example/0/jobs.xml",
                "feed_url": f"https://{company_id}.example/0/jobs.xml",
                "career_url": f"https://{company_id}.example/0",
                "collection_strategy": "RSS", "discovered_automatically": True,
                "confidence": 0.88,
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), companies)
            connection.execute(m.company_sources.insert(), sources)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.root, operation_mode="FIXTURE"))
        self.expected_ids = sorted(row["id"] for row in sources)

    def test_all_acceptance_callers_read_all_105_sources_across_pages(self):
        view_requests = []

        def read(method, path, params=None):
            self.assertEqual(method, "GET")
            if path == "/company-sources/view":
                view_requests.append(dict(params))
            response = self.client.get(path, params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def request(path):
            if path.startswith("/company-sources/view?"):
                parsed = urlsplit(path)
                view_requests.append({key: values[0] for key, values in parse_qs(parsed.query).items()})
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        public_rows = public_employer_sources(read, "fixture")
        employer_rows = employer_sources(request, "fixture")
        containment_rows = _read_company_source_view(
            lambda method, path, params=None: read(method, path, params=params), "fixture")
        stack_rows = fetch_company_source_view(
            lambda method, path, params=None: read(method, path, params=params), "fixture")

        class Session:
            def get(self, path):
                return request(path)

        monitoring_rows = _company_source_rows(Session(), "fixture")

        for label, rows in (
            ("public_employer", public_rows), ("employer", employer_rows),
            ("containment", containment_rows), ("stack", stack_rows),
            ("monitoring", monitoring_rows),
        ):
            with self.subTest(caller=label):
                self.assertEqual(sorted(row["id"] for row in rows), self.expected_ids)
        self.assertTrue(any(params.get("cursor") for params in view_requests))
        self.assertTrue(all(int(params.get("limit", 0)) == 100 for params in view_requests))
        self.assertGreaterEqual(len(view_requests), 10)


if __name__ == "__main__":
    unittest.main()
