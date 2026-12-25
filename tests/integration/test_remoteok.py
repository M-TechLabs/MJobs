"""Integration and contract tests for the Remote OK global job-source adapter (MJ-REQ-017.S07)."""
from pathlib import Path
import tempfile
import threading
import time
import unittest

import httpx
from fastapi.testclient import TestClient
from workers.operations import OperationCancelled
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.remoteok import RemoteOK, SourceError
from services.discovery.sources.collect import configure_source, collect_source
from services.discovery.sources.registry import source_adapter
from services.discovery.search_semantics import filter_jobs
from tests.integration.test_spine import PROFILE

RAW_REMOTEOK_PAYLOAD = [
    {
        "legal": "Remote OK API is free for personal use.",
        "last_updated": "2026-10-06T18:00:00+00:00",
    },
    {
        "id": "2001",
        "slug": "remote-senior-backend-engineer-cloudscale-2001",
        "epoch": 1791205202,
        "date": "2026-10-05T13:00:02+00:00",
        "company": "CloudScale Inc",
        "company_logo": "https://remoteok.com/assets/cloudscale.png",
        "position": "Senior Backend Engineer",
        "tags": ["python", "golang", "kubernetes", "full time"],
        "description": "<p>Lead distributed systems development with Python and Kubernetes. &lt;script&gt;evil()&lt;/script&gt;</p>",
        "location": "Worldwide",
        "apply_url": "https://remoteok.com/remote-jobs/remote-senior-backend-engineer-cloudscale-2001",
        "salary_min": 140000,
        "salary_max": 180000,
        "url": "https://remoteok.com/remote-jobs/remote-senior-backend-engineer-cloudscale-2001",
    },
    {
        "id": "2002",
        "slug": "remote-frontend-developer-pixelcraft-2002",
        "epoch": 1791206000,
        "date": "2026-10-05T14:30:00+00:00",
        "company": "PixelCraft Studios",
        "company_logo": "",
        "position": "Frontend Developer",
        "tags": ["react", "typescript", "css", "part time"],
        "description": "<p>Build delightful user interfaces with React and TypeScript.</p>",
        "location": "USA Only",
        "apply_url": "https://remoteok.com/remote-jobs/remote-frontend-developer-pixelcraft-2002",
        "salary_min": 0,
        "salary_max": 0,
        "url": "https://remoteok.com/remote-jobs/remote-frontend-developer-pixelcraft-2002",
    },
]


class RemoteOKTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.requests = []

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def transport(self, request):
        self.requests.append(request)
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "remoteok.com")
        self.assertEqual(request.url.path, "/api")
        return httpx.Response(200, json=RAW_REMOTEOK_PAYLOAD)

    def test_search_contract_and_multi_company_attribution(self):
        adapter = RemoteOK(transport=httpx.MockTransport(self.transport))
        batch = adapter.search()
        self.assertEqual(batch.endpoint, "https://remoteok.com/api")
        # Metadata dict at index 0 is skipped; exactly 2 job items returned
        self.assertEqual(len(batch.items), 2)

        first = batch.items[0]
        self.assertEqual(first.raw["id"], "2001")
        self.assertEqual(first.company.name, "CloudScale Inc")
        self.assertEqual(first.company.identity_parts, ("remoteok", "cloudscale-inc"))
        self.assertEqual(first.company.domain, "https://remoteok.com")

        second = batch.items[1]
        self.assertEqual(second.raw["id"], "2002")
        self.assertEqual(second.company.name, "PixelCraft Studios")
        self.assertEqual(second.company.identity_parts, ("remoteok", "pixelcraft-studios"))

        self.assertIsNone(batch.source_company)
        self.assertEqual(adapter.health(), "HEALTHY")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].headers["user-agent"], "MJobs-Discovery/1.0")
        self.assertEqual(self.requests[0].headers["accept"], "application/json")

    def test_search_reads_fresh_body_without_conditional_headers_or_cache(self):
        payloads = (
            [{"id": "fresh-1", "position": "First Read", "company": "Fresh Co"}],
            [{"id": "fresh-2", "position": "Second Read", "company": "Fresh Co"}],
        )

        def changing_transport(request):
            self.requests.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url, httpx.URL("https://remoteok.com/api"))
            self.assertEqual(request.headers["user-agent"], "MJobs-Discovery/1.0")
            self.assertEqual(request.headers["accept"], "application/json")
            self.assertIsNone(request.headers.get("if-none-match"))
            self.assertIsNone(request.headers.get("if-modified-since"))
            self.assertIsNone(request.headers.get("cache-control"))
            return httpx.Response(200, json=payloads[len(self.requests) - 1])

        adapter = RemoteOK(transport=httpx.MockTransport(changing_transport))
        first = adapter.search()
        second = adapter.search()

        self.assertEqual([item.raw["id"] for item in first.items], ["fresh-1"])
        self.assertEqual([item.raw["id"] for item in second.items], ["fresh-2"])
        self.assertEqual(len(self.requests), 2)

    def test_normalize_maps_to_canonical_job_fields(self):
        adapter = RemoteOK()
        normalized = adapter.normalize(RAW_REMOTEOK_PAYLOAD[1])

        self.assertEqual(normalized["requisition"], "2001")
        self.assertEqual(normalized["title"], "Senior Backend Engineer")
        self.assertIn("Python", normalized["description"])
        self.assertNotIn("<p>", normalized["description"])
        self.assertNotIn("<script>", normalized["description"])
        self.assertEqual(normalized["remote_type"], "REMOTE")
        self.assertEqual(normalized["location"], "Worldwide")
        self.assertEqual(normalized["application_url"], "https://remoteok.com/remote-jobs/remote-senior-backend-engineer-cloudscale-2001")

        attrs = normalized["attributes"]
        self.assertEqual(attrs["provider"], "remoteok")
        self.assertEqual(attrs["company_name"], "CloudScale Inc")
        self.assertEqual(attrs["native_posting_id"], 2001)
        self.assertEqual(attrs["employment_type"], "FULL_TIME")
        self.assertIn("Python", normalized["skills"])
        self.assertEqual(attrs["salary_min"], 140000.0)
        self.assertEqual(attrs["salary_max"], 180000.0)
        self.assertEqual(attrs["salary_currency"], "USD")
        self.assertEqual(attrs["salary_period"], "YEAR")
        self.assertEqual(attrs["salary_source"], "SOURCE_PROVIDED")
        self.assertEqual(attrs["reported_posted_at"], "2026-10-05T13:00:02+00:00")

    def test_search_preserves_remote_region_evidence_and_unknown_locations(self):
        payload = [
            {"id": "us", "position": "US Engineer", "company": "A", "location": "USA Only"},
            {"id": "ca", "position": "CA Engineer", "company": "B", "location": "Canada Only"},
            {"id": "world", "position": "Global Engineer", "company": "C", "location": "Worldwide"},
            {"id": "unknown", "position": "Remote Engineer", "company": "D", "location": "Various"},
            {"id": "malformed", "position": "Remote Engineer", "company": "E",
             "location": ["USA Only"], "description": "Remote worldwide for global applicants."},
        ]
        adapter = RemoteOK(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=payload)))

        batch = adapter.search()
        normalized = {item.raw["id"]: adapter.normalize(item.raw) for item in batch.items}

        self.assertEqual(normalized["us"]["attributes"]["remote_regions"], ["US"])
        self.assertEqual(normalized["ca"]["attributes"]["remote_regions"], ["CA"])
        self.assertEqual(normalized["world"]["attributes"]["remote_regions"], ["WORLDWIDE"])
        self.assertEqual(normalized["unknown"]["attributes"]["remote_regions"], [])
        self.assertEqual(normalized["malformed"]["location"], "Unknown")
        self.assertEqual(normalized["malformed"]["attributes"]["remote_regions"], [])

    def test_structured_region_wins_conflicting_description_through_collection_and_filter(self):
        raw = {
            "id": "region-conflict", "position": "Remote Engineer", "company": "Region Test Co",
            "location": "USA Only",
            "description": "Remote Canada only; this worldwide team welcomes global applicants.",
            "url": "https://remoteok.com/remote-jobs/region-conflict",
        }
        source_id = configure_source(self.store, "default", provider="remoteok")
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[raw]))

        collect_source(self.store, source_id, "fixture", transport=transport)

        with self.store.engine.connect() as connection:
            persisted = connection.execute(select(m.jobs)).mappings().one()
        job = {
            "title": persisted["title"], "description": persisted["description"],
            "location": persisted["location"], "remote_type": persisted["remote_type"],
            "skills": [], "company": "Region Test Co", "attributes": persisted["attributes"],
        }
        self.assertEqual(job["location"], "USA Only")
        self.assertEqual(job["attributes"]["remote_regions"], ["US"])
        self.assertEqual(len(filter_jobs([job], {"remote_regions": ["US"]})), 1)
        self.assertEqual(filter_jobs([job], {"remote_regions": ["CA"]}), [])

    def test_structured_location_regions_fail_closed_and_gate_profile_filters(self):
        display_cutoff_exclusion = "Worldwide" + " " * 1000 + "except USA"
        raw_cutoff_exclusion = "Worldwide" + " " * 500_000 + "except USA"
        payload = [
            {"id": "structured-us", "position": "Structured US", "company": "US Co",
             "location": "USA Only", "description": "Applicants must reside in Canada."},
            {"id": "structured-ca", "position": "Structured Canada", "company": "CA Co",
             "location": "Canada Only", "description": "Applicants must reside in the US."},
            {"id": "structured-world", "position": "Structured Worldwide", "company": "World Co",
             "location": "Worldwide", "description": "Applicants must reside in Canada."},
            {"id": "structured-states", "position": "Structured States", "company": "States Co",
             "location": "TX, OK, AR, KS", "description": "Applicants must reside in Canada."},
            {"id": "world-except-us", "position": "Worldwide Except US", "company": "Except Co",
             "location": "Worldwide except USA", "description": "Synthetic engineering responsibilities."},
            {"id": "conditional", "position": "Conditional US", "company": "Conditional Co",
             "location": "USA Only if applicants reside in Canada", "description": "Synthetic engineering responsibilities."},
            {"id": "mixed", "position": "Mixed Regions", "company": "Mixed Co",
             "location": "USA and Canada", "description": "Synthetic engineering responsibilities."},
            {"id": "bad-states", "position": "Invalid State List", "company": "Invalid State Co",
             "location": "TX, ZZ, OK", "description": "Synthetic engineering responsibilities."},
            {"id": "display-cutoff", "position": "Display Cutoff", "company": "Display Cutoff Co",
             "location": display_cutoff_exclusion, "description": "Synthetic engineering responsibilities."},
            {"id": "raw-cutoff", "position": "Raw Cutoff", "company": "Raw Cutoff Co",
             "location": raw_cutoff_exclusion, "description": "Synthetic engineering responsibilities."},
            {"id": "generic-description", "position": "Description Geography", "company": "Description Co",
             "location": "Remote", "description": "Applicants must reside in Canada."},
            {"id": "malformed-description", "position": "Malformed Location", "company": "Malformed Co",
             "location": ["Remote"], "description": "Applicants must reside in Canada."},
        ]
        source_id = configure_source(self.store, "default", provider="remoteok")
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))

        collect_source(self.store, source_id, "fixture", transport=transport)

        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.jobs)).mappings().all()
        by_title = {row["title"]: row for row in rows}
        expected_regions = {
            "Structured US": ["US"], "Structured Canada": ["CA"],
            "Structured Worldwide": ["WORLDWIDE"],
            "Structured States": ["AR", "KS", "OK", "TX"],
        }
        for title, regions in expected_regions.items():
            self.assertEqual(by_title[title]["attributes"]["remote_regions"], regions)
            self.assertEqual(by_title[title]["remote_type"], "REMOTE")
        unknown_titles = {
            "Worldwide Except US", "Conditional US", "Mixed Regions", "Invalid State List",
            "Display Cutoff", "Raw Cutoff", "Description Geography", "Malformed Location",
        }
        for title in unknown_titles:
            with self.subTest(title=title):
                attributes = by_title[title]["attributes"]
                self.assertEqual(attributes["remote_regions"], [])
                self.assertIsNone(attributes["country"])
                self.assertIsNone(attributes["state"])
                self.assertIsNone(attributes["city"])
                self.assertEqual(by_title[title]["remote_type"], "REMOTE")
        self.assertEqual(by_title["Worldwide Except US"]["location"], "Worldwide except USA")
        self.assertEqual(by_title["Conditional US"]["location"],
                         "USA Only if applicants reside in Canada")
        self.assertEqual(by_title["Mixed Regions"]["location"], "USA and Canada")
        self.assertEqual(by_title["Invalid State List"]["location"], "TX, ZZ, OK")
        for title in ("Display Cutoff", "Raw Cutoff"):
            self.assertTrue(by_title[title]["location"].startswith("Worldwide"))
            self.assertLessEqual(len(by_title[title]["location"]), 1000)
        self.assertEqual(by_title["Description Geography"]["location"], "Remote")
        self.assertEqual(by_title["Description Geography"]["description"],
                         "Applicants must reside in Canada.")
        self.assertEqual(by_title["Malformed Location"]["location"], "Unknown")

        for region, expected_titles in {
            "US": {"Structured US"}, "CA": {"Structured Canada"},
            "WORLDWIDE": {"Structured Worldwide"}, "TX": {"Structured States"},
        }.items():
            with self.subTest(region=region):
                matches = self.store.jobs(search_criteria={"remote_regions": [region]})
                self.assertEqual({job["title"] for job in matches}, expected_titles)

    def test_multistate_residency_uses_remote_regions_in_saved_searches(self):
        payload = [
            {"id": "ca-tx", "position": "State Restricted", "company": "States Co",
             "location": "CA, TX", "description": "Synthetic engineering responsibilities."},
            {"id": "canada", "position": "Canada Restricted", "company": "Canada Co",
             "location": "Canada Only", "description": "Synthetic engineering responsibilities."},
        ]
        source_id = configure_source(self.store, "default", provider="remoteok")
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))

        collect_source(self.store, source_id, "fixture", transport=transport)

        cases = (
            ("canada", "remote_regions", ["CA"], {"Canada Restricted"}),
            ("california", "remote_regions", ["California"], {"State Restricted"}),
            ("texas", "remote_regions", ["TX"], {"State Restricted"}),
            ("two-states", "remote_regions", ["California", "TX"], {"State Restricted"}),
            ("mixed", "remote_regions", ["CA", "TX"], {"Canada Restricted", "State Restricted"}),
            ("nationwide", "remote_regions", ["US"], set()),
            ("physical-california", "states", ["CA"], set()),
            ("physical-texas", "states", ["TX"], set()),
        )
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        with TestClient(app) as client:
            for name, field, values, expected_titles in cases:
                with self.subTest(search=name):
                    saved = client.put("/search-profiles", json={
                        "id": name, "profile_id": "fixture", "name": name,
                        "enabled": False, field: values,
                    })
                    self.assertEqual(saved.status_code, 200, saved.text)
                    readback = client.get(f"/search-profiles/{name}")
                    self.assertEqual(readback.status_code, 200, readback.text)
                    criteria = readback.json()["criteria"]
                    self.assertEqual(criteria[field], values)
                    matches = self.store.jobs(profile_id="fixture", search_criteria=criteria)
                    self.assertEqual({job["title"] for job in matches}, expected_titles)
                    results = client.get("/jobs", params={
                        "profile_id": "fixture", "search_profile_id": name,
                    })
                    self.assertEqual(results.status_code, 200, results.text)
                    self.assertEqual({job["title"] for job in results.json()["jobs"]}, expected_titles)

        jobs = {job["title"]: job for job in self.store.jobs(
            search_criteria={"remote": "REQUIRED"})}
        self.assertEqual(set(jobs), {"State Restricted", "Canada Restricted"})
        state_job = jobs["State Restricted"]
        self.assertEqual(state_job["location"], "CA, TX")
        self.assertEqual(state_job["attributes"]["country"], "US")
        self.assertIsNone(state_job["attributes"]["state"])
        self.assertEqual(state_job["attributes"]["remote_regions"], ["California", "TX"])
        self.assertEqual(jobs["Canada Restricted"]["attributes"]["remote_regions"], ["CA"])

    def test_ambiguous_country_codes_do_not_grant_state_eligibility(self):
        # A bare list of two-letter global location codes needs independent US
        # evidence. Description prose is never authoritative geography.
        locations = {
            "Ambiguous DE CA": "DE, CA",
            "Ambiguous AL IN": "AL, IN",
            "Ambiguous CA CO": "CA, CO",
            "Ambiguous prefixed": "Remote CA, GA only",
            "Ambiguous lower case": "me, ne",
            "Country list": "US, CA",
            "Mixed invalid": "CA, TX, ZZ",
            "Duplicate list": "CA, CA, TX",
            "Explicit invalid": "US: CA, ZZ",
            "Explicit exclusion": "US: DE, CA except TX",
            "Valid CA TX": "CA, TX",
            "Explicit US states": "US: DE, CA",
            "Explicit full US states": "Remote United States: IN, AL only",
            "Canada Restricted": "Canada Only",
            "US Restricted": "USA Only",
        }
        payload = [
            {"id": str(81000 + i), "position": title, "company": "Geo Test Co",
             "location": location, "description": "Applicants in USA and Canada."}
            for i, (title, location) in enumerate(locations.items())
        ]
        source_id = configure_source(self.store, "default", provider="remoteok")
        requests = []

        def transport(request):
            requests.append(request)
            return httpx.Response(200, json=payload)

        collect_source(self.store, source_id, "fixture", transport=httpx.MockTransport(transport))
        self.assertEqual(len(requests), 1)
        expected_regions = {
            "Valid CA TX": ("US", ["California", "TX"]),
            "Explicit US states": ("US", ["California", "DE"]),
            "Explicit full US states": ("US", ["AL", "IN"]),
            "Canada Restricted": ("CA", ["CA"]),
            "US Restricted": ("US", ["US"]),
        }

        def assert_persisted():
            jobs = {job["title"]: job for job in self.store.jobs(
                search_criteria={"remote": "REQUIRED"})}
            self.assertEqual(set(jobs), set(locations))
            for title, job in jobs.items():
                with self.subTest(persisted=title):
                    country, regions = expected_regions.get(title, (None, []))
                    self.assertEqual(job["attributes"]["country"], country)
                    self.assertEqual(job["attributes"]["remote_regions"], regions)
                    self.assertIsNone(job["attributes"]["state"])
                    self.assertEqual(job["location"], locations[title])

        cases = (
            ("amb-ca", "remote_regions", ["CA"], {"Canada Restricted"}),
            ("amb-california", "remote_regions", ["California"],
             {"Valid CA TX", "Explicit US states"}),
            ("amb-texas", "remote_regions", ["TX"], {"Valid CA TX"}),
            ("amb-delaware", "remote_regions", ["DE"], {"Explicit US states"}),
            ("amb-indiana", "remote_regions", ["IN"], {"Explicit full US states"}),
            ("amb-us", "remote_regions", ["US"], {"US Restricted"}),
            ("amb-physical-ca", "states", ["CA"], set()),
            ("amb-physical-tx", "states", ["TX"], set()),
            ("amb-physical-de", "states", ["DE"], set()),
        )

        def verify_saved_searches(create):
            app = create_app(self.store, "http://127.0.0.1:1", self.root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            with TestClient(app) as client:
                for name, field, values, expected_titles in cases:
                    with self.subTest(search=name, create=create):
                        if create:
                            saved = client.put("/search-profiles", json={
                                "id": name, "profile_id": "fixture", "name": name,
                                "enabled": False, field: values,
                            })
                            self.assertEqual(saved.status_code, 200, saved.text)
                        readback = client.get(f"/search-profiles/{name}")
                        self.assertEqual(readback.status_code, 200, readback.text)
                        criteria = readback.json()["criteria"]
                        self.assertEqual(criteria[field], values)
                        matches = self.store.jobs(profile_id="fixture", search_criteria=criteria)
                        self.assertEqual({job["title"] for job in matches}, expected_titles)
                        results = client.get("/jobs", params={
                            "profile_id": "fixture", "search_profile_id": name,
                        })
                        self.assertEqual(results.status_code, 200, results.text)
                        self.assertEqual({job["title"] for job in results.json()["jobs"]},
                                         expected_titles)

        assert_persisted()
        verify_saved_searches(create=True)
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        assert_persisted()
        verify_saved_searches(create=False)

    def test_unmarked_all_country_collision_state_pairs_are_unknown(self):
        # All ISO 3166-1 alpha-2 / US postal state-code overlaps. Exercise
        # every pair rather than only the reviewer's example.
        from itertools import combinations
        from services.discovery.sources.remoteok import _structured_remote_location

        collisions = (
            "AL", "AZ", "AR", "CA", "CO", "DE", "GA", "ID", "IL", "IN", "KY",
            "LA", "ME", "MD", "MA", "MN", "MS", "MO", "MT", "NE", "NC", "PA",
            "SC", "SD", "TN", "VA",
        )
        for left, right in combinations(collisions, 2):
            with self.subTest(left=left, right=right):
                facts = _structured_remote_location(f"{left}, {right}")
                self.assertIsNone(facts["country"])
                self.assertEqual(facts["remote_regions"], [])
                self.assertTrue(facts["remote_indicated"])

    def test_capabilities_and_unsupported_features(self):
        adapter = RemoteOK()
        caps = adapter.capabilities()
        self.assertEqual(caps.strategy, CollectionStrategy.PUBLIC_JSON)
        self.assertTrue(caps.supports(SourceCapability.DISCOVERY))
        self.assertTrue(caps.supports(SourceCapability.JOB_DETAIL))
        self.assertTrue(caps.supports(SourceCapability.SALARY))
        self.assertTrue(caps.supports(SourceCapability.REMOTE_METADATA))
        self.assertTrue(caps.supports(SourceCapability.APPLICATION_REDIRECT))
        self.assertFalse(caps.supports(SourceCapability.DIRECT_APPLICATION))
        self.assertFalse(caps.supports(SourceCapability.APPLICATION_STATUS))

    def test_fetch_job_by_id(self):
        adapter = RemoteOK(transport=httpx.MockTransport(self.transport))
        raw = adapter.fetch(2001)
        self.assertEqual(raw["id"], "2001")
        self.assertEqual(raw["position"], "Senior Backend Engineer")

        raw_str = adapter.fetch("2002")
        self.assertEqual(raw_str["id"], "2002")

        with self.assertRaises(SourceError):
            adapter.fetch(9999)

        with self.assertRaises(ValueError):
            adapter.fetch(0)

        with self.assertRaises(ValueError):
            adapter.fetch("   ")

    def test_search_filtering_and_limits(self):
        def filtered_transport(request):
            self.requests.append(request)
            params = dict(request.url.params)
            self.assertEqual(params.get("tag"), "python")
            return httpx.Response(200, json=RAW_REMOTEOK_PAYLOAD)

        adapter = RemoteOK(transport=httpx.MockTransport(filtered_transport))
        batch = adapter.search(tag="python", limit=1)
        self.assertEqual(len(batch.items), 1)
        self.assertEqual(batch.items[0].raw["id"], "2001")

        with self.assertRaises(ValueError):
            adapter.search(limit=-1)

    def test_salary_parsing_variations(self):
        adapter = RemoteOK()

        # Min only
        job_min_only = {
            "id": 3001,
            "position": "Data Scientist",
            "company": "DataCorp",
            "description": "Analyze big data.",
            "salary_min": 120000,
            "salary_max": 0,
        }
        norm = adapter.normalize(job_min_only)
        self.assertEqual(norm["attributes"]["salary_min"], 120000.0)
        self.assertIsNone(norm["attributes"]["salary_max"])
        self.assertEqual(norm["attributes"]["salary_period"], "YEAR")

        # Max only
        job_max_only = {
            "id": 3002,
            "position": "Junior Analyst",
            "company": "DataCorp",
            "description": "Analyze reports.",
            "salary_min": 0,
            "salary_max": 80000,
        }
        norm = adapter.normalize(job_max_only)
        self.assertIsNone(norm["attributes"]["salary_min"])
        self.assertEqual(norm["attributes"]["salary_max"], 80000.0)
        self.assertEqual(norm["attributes"]["salary_period"], "YEAR")

        # Fallback to description
        job_desc_sal = {
            "id": 3003,
            "position": "DevOps Engineer",
            "company": "DataCorp",
            "description": "Salary: $95,000 - $115,000 / year. Cloud infrastructure.",
            "salary_min": 0,
            "salary_max": 0,
        }
        norm = adapter.normalize(job_desc_sal)
        self.assertEqual(norm["attributes"]["salary_min"], 95000.0)
        self.assertEqual(norm["attributes"]["salary_max"], 115000.0)
        self.assertEqual(norm["attributes"]["salary_period"], "YEAR")

    def test_error_handling_and_health_states(self):
        def error_transport(request):
            if "tag=redirect" in str(request.url):
                return httpx.Response(302, headers={"location": "https://remoteok.com/api"})
            if "tag=status-500" in str(request.url):
                return httpx.Response(500, text="Server Error")
            if "tag=status-429" in str(request.url):
                return httpx.Response(429, headers={"retry-after": "45"}, text="Rate limited")
            if "tag=invalid-json" in str(request.url):
                return httpx.Response(200, text="<html>cloudflare challenge</html>")
            if "tag=dict-not-list" in str(request.url):
                return httpx.Response(200, json={"error": "not a list"})
            raise httpx.ConnectTimeout("connection timed out")

        # 500 error
        adapter = RemoteOK(transport=httpx.MockTransport(error_transport))
        with self.assertRaises(SourceError) as cm:
            adapter.search(tag="redirect")
        self.assertEqual(cm.exception.code, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(cm.exception.retry_seconds, 60)
        self.assertIsNone(cm.exception.__cause__)
        self.assertIsNone(cm.exception.__context__)
        self.assertEqual(adapter.health(), "SOURCE_REDIRECT_BLOCKED")

        with self.assertRaises(SourceError) as cm:
            adapter.search(tag="status-500")
        self.assertEqual(cm.exception.code, "SOURCE_SERVER_ERROR")
        self.assertEqual(adapter.health(), "SOURCE_SERVER_ERROR")

        # 429 error
        with self.assertRaises(SourceError) as cm:
            adapter.search(tag="status-429")
        self.assertEqual(cm.exception.code, "SOURCE_RATE_LIMITED")
        self.assertEqual(cm.exception.retry_seconds, 45)
        self.assertEqual(adapter.health(), "SOURCE_RATE_LIMITED")

        # Invalid json (html)
        with self.assertRaises(SourceError) as cm:
            adapter.search(tag="invalid-json")
        self.assertEqual(cm.exception.code, "SOURCE_PAYLOAD_INVALID")

        # Dict instead of expected list
        with self.assertRaises(SourceError) as cm:
            adapter.search(tag="dict-not-list")
        self.assertEqual(cm.exception.code, "SOURCE_PAYLOAD_INVALID")

        # Timeout
        with self.assertRaises(SourceError) as cm:
            adapter.search()
        self.assertEqual(cm.exception.code, "SOURCE_TIMEOUT")
        self.assertEqual(adapter.health(), "SOURCE_TIMEOUT")

    def test_registry_integration(self):
        policy = {"provider": "remoteok", "tenant": "default", "request_timeout": 15, "rate_limit": 30, "concurrency": 2}
        adapter = source_adapter(policy)
        self.assertIsInstance(adapter, RemoteOK)
        self.assertEqual(adapter.request_timeout, 15)
        self.assertEqual(adapter.rate_limit, 30)
        self.assertEqual(adapter.concurrency, 2)

        # Alias remote_ok
        policy_alias = {"provider": "remote_ok", "tenant": "default"}
        adapter_alias = source_adapter(policy_alias)
        self.assertIsInstance(adapter_alias, RemoteOK)

    def test_collect_source_persists_multi_company_jobs(self):
        source_id = configure_source(self.store, "default", provider="remoteok", poll_interval=300)
        self.assertTrue(source_id)

        collect_source(self.store, source_id, "fixture", transport=httpx.MockTransport(self.transport))

        with self.store.engine.connect() as conn:
            companies = conn.execute(select(m.companies)).mappings().all()
            company_names = {c["name"] for c in companies}
            self.assertIn("CloudScale Inc", company_names)
            self.assertIn("PixelCraft Studios", company_names)

            postings = conn.execute(select(m.postings)).mappings().all()
            self.assertEqual(len(postings), 2)

            snapshots = conn.execute(select(m.posting_snapshots)).mappings().all()
            self.assertEqual(len(snapshots), 2)

            source_row = conn.execute(select(m.job_sources).where(m.job_sources.c.id == source_id)).mappings().one()
            self.assertEqual(source_row["health_status"], "HEALTHY")
            self.assertEqual(source_row["provider"], "remoteok")
            self.assertEqual(source_row["strategy"], "PUBLIC_JSON")
            self.assertEqual(source_row["jobs_seen"], 2)

    def test_malformed_optional_salary_does_not_abort_collection(self):
        payload = [RAW_REMOTEOK_PAYLOAD[0],
                   {**RAW_REMOTEOK_PAYLOAD[1], "salary_min": "Infinity", "salary_max": 180000},
                   {**RAW_REMOTEOK_PAYLOAD[2], "salary_min": True, "salary_max": 10 ** 400}]
        source_id = configure_source(self.store, "default", provider="remoteok")
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))

        collect_source(self.store, source_id, "fixture", transport=transport)

        with self.store.engine.connect() as connection:
            jobs = connection.execute(select(m.jobs)).mappings().all()
            self.assertEqual(len(jobs), 2)
            by_title = {job["title"]: job["attributes"] for job in jobs}
            senior = by_title["Senior Backend Engineer"]
            self.assertIsNone(senior["salary_min"])
            self.assertEqual(senior["salary_max"], 180000.0)
            frontend = by_title["Frontend Developer"]
            self.assertIsNone(frontend["salary_min"])
            self.assertIsNone(frontend["salary_max"])
            self.assertEqual(frontend["salary_source"], "UNKNOWN")
            self.assertEqual(len(connection.execute(select(m.postings)).all()), 2)
            self.assertEqual(len(connection.execute(select(m.posting_snapshots)).all()), 2)
            source = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id)).mappings().one()
            self.assertEqual(source["health_status"], "HEALTHY")
            self.assertEqual(source["jobs_seen"], 2)

    def test_live_bounded_search_read_only(self):
        """Bounded live read-only verification against Remote OK public API when enabled."""
        import os
        if os.environ.get("MJOBS_ENABLE_LIVE_TESTS") != "1":
            self.skipTest("NOT_RUN: bounded live source checks require MJOBS_ENABLE_LIVE_TESTS=1")
        adapter = RemoteOK(request_timeout=15)
        batch = adapter.search(tag="engineer", limit=3)
        self.assertGreater(len(batch.items), 0)
        self.assertLessEqual(len(batch.items), 3)
        for item in batch.items:
            norm = adapter.normalize(item.raw)
            self.assertTrue(norm["title"])
            self.assertTrue(norm["requisition"])
            self.assertEqual(norm["remote_type"], "REMOTE")
            self.assertEqual(norm["attributes"]["provider"], "remoteok")
            self.assertEqual(norm["attributes"]["lifecycle_claim"], "ACTIVE")

    def test_payload_limit_rejected(self):
        class LargeStream(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(80):
                    yield b"x" * 65536

        adapter = RemoteOK(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=LargeStream())))
        with self.assertRaises(SourceError) as cm:
            adapter.search()
        self.assertEqual(cm.exception.code, "SOURCE_PAYLOAD_LIMIT")
        self.assertEqual(adapter.health(), "SOURCE_PAYLOAD_LIMIT")

    def test_budget_timeout_and_time_limit(self):
        class SlowStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b'[{"legal": "notice"}, '
                time.sleep(0.1)
                yield b']'

        class BudgetCheck:
            def __call__(self):
                pass

            def remaining_seconds(self):
                return 0.05

        adapter = RemoteOK(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=SlowStream())),
            check=BudgetCheck(),
        )
        with self.assertRaises(SourceError) as cm:
            adapter.search()
        self.assertEqual(cm.exception.code, "SOURCE_TIME_LIMIT")
        self.assertEqual(adapter.health(), "SOURCE_TIME_LIMIT")

    def test_cancellation_during_stream_preserves_error_and_source_health(self):
        source_id = configure_source(self.store, "default", provider="remoteok")
        cancelled = threading.Event()
        worker_ready = threading.Event()
        release_worker = threading.Event()
        stream_started = threading.Event()
        release_stream = threading.Event()
        cancellation = OperationCancelled("synthetic stream cancel")
        errors = []

        class StalledStream(httpx.SyncByteStream):
            def __iter__(self):
                stream_started.set()
                # Far longer than the join below: only close() can release it in time.
                release_stream.wait(timeout=60)
                yield b'[{"legal": "notice"}]'

            def close(self):
                release_stream.set()

        def check():
            if cancelled.is_set():
                raise cancellation

        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=StalledStream()))

        def collect():
            worker_ready.set()
            if not release_worker.wait(timeout=60):
                errors.append(TimeoutError("collector worker release timed out"))
                return
            try:
                collect_source(self.store, source_id, "fixture", check=check, transport=transport)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=collect)
        thread.start()

        def cleanup_worker():
            cancelled.set()
            release_worker.set()
            release_stream.set()
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive(), "collector worker did not stop during fixture cleanup")

        self.addCleanup(cleanup_worker)
        self.assertTrue(worker_ready.wait(timeout=10), "collector worker did not start")
        release_worker.set()
        self.assertTrue(stream_started.wait(timeout=10), "collector did not enter the response stream")
        cancelled.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [cancellation])

        with self.store.engine.connect() as conn:
            source = conn.execute(select(m.job_sources).where(m.job_sources.c.id == source_id)).mappings().one()
            self.assertEqual(source["health_status"], "NOT_CHECKED")
            self.assertEqual(source["consecutive_failures"], 0)
            self.assertIsNone(source["last_error"])


if __name__ == "__main__":
    unittest.main()

